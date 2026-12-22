//! Decode and validate the studio's untrusted still image inside the bounded
//! native renderer. Do not modify the bytes that the owner selected.
use libjpeg_turbo_rs::{DecodeLimits, Decoder as JpegDecoder};
use std::io::Cursor;

pub(crate) const MAX_BYTES: usize = 6 * 1024 * 1024;
const MAX_SIDE: u32 = 5000;
const MIN_SIDE: u32 = 450;
const MAX_DECODED_BYTES: usize = 100_000_000;
const DECODER_MEMORY_LIMIT: usize = 128 * 1024 * 1024;

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum AdImageError {
    TooLarge,
    Dimensions,
    Invalid,
}

impl AdImageError {
    pub(crate) fn code(&self) -> &'static str {
        match self {
            Self::TooLarge => "AD_IMAGE_TOO_LARGE",
            Self::Dimensions => "AD_IMAGE_DIMENSIONS",
            Self::Invalid => "AD_IMAGE_INVALID",
        }
    }
}

fn dimensions(width: u32, height: u32) -> Result<(), AdImageError> {
    if (MIN_SIDE..=MAX_SIDE).contains(&width) && (MIN_SIDE..=MAX_SIDE).contains(&height) {
        Ok(())
    } else {
        Err(AdImageError::Dimensions)
    }
}

/// Require a single container, rather than accepting a valid first image
/// followed by arbitrary trailing bytes. The decoder verifies CRC and pixels.
fn single_png_container(data: &[u8]) -> bool {
    let mut offset = 8usize;
    while let Some(header) = data.get(offset..offset.saturating_add(8)) {
        let size = u32::from_be_bytes(header[..4].try_into().expect("fixed chunk length")) as usize;
        let Some(end) = offset
            .checked_add(12)
            .and_then(|start| start.checked_add(size))
        else {
            return false;
        };
        if end > data.len() {
            return false;
        }
        if &header[4..8] == b"IEND" {
            return size == 0 && end == data.len();
        }
        offset = end;
    }
    false
}

fn inspect_png(data: &[u8]) -> Result<(), AdImageError> {
    if !single_png_container(data) {
        return Err(AdImageError::Invalid);
    }
    let mut decoder = png::Decoder::new(Cursor::new(data));
    decoder.set_limits(png::Limits {
        bytes: DECODER_MEMORY_LIMIT,
    });
    decoder.set_transformations(png::Transformations::STRIP_16);
    let mut reader = decoder.read_info().map_err(|_| AdImageError::Invalid)?;
    dimensions(reader.info().width, reader.info().height)?;
    // No motion or alternate frame may be introduced through an image action.
    if reader.info().animation_control.is_some() {
        return Err(AdImageError::Dimensions);
    }
    let size = reader.output_buffer_size();
    if size == 0 || size > MAX_DECODED_BYTES {
        return Err(AdImageError::Invalid);
    }
    let mut image = vec![0; size];
    reader
        .next_frame(&mut image)
        .map_err(|_| AdImageError::Invalid)?;
    reader.finish().map_err(|_| AdImageError::Invalid)
}

// Framing only: entropy decoding and validation belong to the JPEG codec.
// Stop at the first unescaped EOI; embedded metadata thumbnails are skipped
// according to segment lengths. No second decoder or pixel interpretation.
fn single_jpeg_container(data: &[u8]) -> bool {
    let mut offset = 2usize;
    let mut entropy = false;
    while offset < data.len() {
        if data[offset] != 0xff {
            if !entropy {
                return false;
            }
            offset += 1;
            continue;
        }
        offset += 1;
        while data.get(offset) == Some(&0xff) {
            offset += 1;
        }
        let Some(&marker) = data.get(offset) else {
            return false;
        };
        offset += 1;
        match marker {
            0x00 | 0xd0..=0xd7 if entropy => continue,
            0xd9 => return offset == data.len(),
            0xd8 | 0x00 | 0xd0..=0xd7 => return false,
            0x01 => continue,
            _ => {}
        }
        let Some(length) = data.get(offset..offset + 2) else {
            return false;
        };
        let size = usize::from(u16::from_be_bytes([length[0], length[1]]));
        if size < 2 || offset + size > data.len() {
            return false;
        }
        if marker == 0xe2 && data[offset + 2..offset + size].starts_with(b"MPF\0") {
            return false;
        }
        offset += size;
        entropy = marker == 0xda;
    }
    false
}

fn inspect_jpeg(data: &[u8]) -> Result<(), AdImageError> {
    if !single_jpeg_container(data) {
        return Err(AdImageError::Invalid);
    }
    let limits = DecodeLimits {
        max_width: MAX_SIDE as usize,
        max_height: MAX_SIDE as usize,
        max_pixels: u64::from(MAX_SIDE) * u64::from(MAX_SIDE),
        max_scans: 128,
        max_memory: Some(512 * 1024 * 1024),
    };
    let mut decoder =
        JpegDecoder::new_with_limits(data, limits).map_err(|_| AdImageError::Invalid)?;
    dimensions(
        decoder.header().width.into(),
        decoder.header().height.into(),
    )?;
    decoder.set_stop_on_warning(true);
    let decoded = decoder.decode_image().map_err(|_| AdImageError::Invalid)?;
    if !decoded.warnings.is_empty()
        || decoded.data.is_empty()
        || decoded.data.len() > MAX_DECODED_BYTES
    {
        return Err(AdImageError::Invalid);
    }
    Ok(())
}

pub(crate) fn inspect(data: &[u8]) -> Result<(), AdImageError> {
    if data.len() > MAX_BYTES {
        return Err(AdImageError::TooLarge);
    }
    if data.starts_with(b"\x89PNG\r\n\x1a\n") {
        inspect_png(data)
    } else if data.starts_with(b"\xff\xd8") {
        inspect_jpeg(data)
    } else {
        Err(AdImageError::Invalid)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn png_image(width: u32, height: u32, animation: bool) -> Vec<u8> {
        let mut output = Vec::new();
        {
            let mut encoder = png::Encoder::new(&mut output, width, height);
            encoder.set_color(png::ColorType::Grayscale);
            encoder.set_depth(png::BitDepth::Eight);
            if animation {
                encoder.set_animated(1, 0).unwrap();
            }
            let mut writer = encoder.write_header().unwrap();
            writer
                .write_image_data(&vec![128; (width * height) as usize])
                .unwrap();
        }
        output
    }

    #[test]
    fn png_validation_preserves_size_limits_and_rejects_animation_and_corruption() {
        let valid = png_image(450, 600, false);
        assert!(inspect(&valid).is_ok());
        assert_eq!(
            inspect(&png_image(449, 600, false)),
            Err(AdImageError::Dimensions)
        );
        assert_eq!(
            inspect(&png_image(5001, 450, false)),
            Err(AdImageError::Dimensions)
        );
        assert_eq!(
            inspect(&png_image(450, 600, true)),
            Err(AdImageError::Dimensions)
        );
        let mut broken = valid.clone();
        let data_start = broken.windows(4).position(|w| w == b"IDAT").unwrap() + 4;
        broken[data_start] ^= 0x80;
        assert_eq!(inspect(&broken), Err(AdImageError::Invalid));
        assert_eq!(
            inspect(&valid[..valid.len() - 12]),
            Err(AdImageError::Invalid)
        );
        assert_eq!(
            inspect(&vec![0; MAX_BYTES + 1]),
            Err(AdImageError::TooLarge)
        );
        let mut concatenated = valid.clone();
        concatenated.extend_from_slice(&valid);
        assert_eq!(inspect(&concatenated), Err(AdImageError::Invalid));
        assert_eq!(inspect(b"not an image"), Err(AdImageError::Invalid));
    }

    #[test]
    fn jpeg_decodes_baseline_and_progressive_and_rejects_truncation() {
        for data in [
            include_bytes!("../../../tests/fixtures/native_chart/ad-baseline.jpg").as_slice(),
            include_bytes!("../../../tests/fixtures/native_chart/ad-progressive.jpg").as_slice(),
        ] {
            assert!(inspect(data).is_ok());
            let mut concatenated = data.to_vec();
            concatenated.extend_from_slice(data);
            assert_eq!(inspect(&concatenated), Err(AdImageError::Invalid));
            assert_eq!(inspect(&data[..data.len() - 2]), Err(AdImageError::Invalid));
            for fraction in [2, 3, 5] {
                let mut damaged = data[..data.len() / fraction].to_vec();
                damaged.extend_from_slice(b"\xff\xd9");
                assert_eq!(
                    inspect(&damaged),
                    Err(AdImageError::Invalid),
                    "premature EOI at 1/{fraction} for fixture {} bytes",
                    data.len()
                );
            }
            // An MPF index is a multi-picture container, not a single still.
            let mut mpf = data[..2].to_vec();
            mpf.extend_from_slice(b"\xff\xe2\x00\x06MPF\0");
            mpf.extend_from_slice(&data[2..]);
            assert_eq!(inspect(&mpf), Err(AdImageError::Invalid));
        }
    }
}
