# Windows live incoming-message evidence

The Windows candidate harness requires an explicit `reply_evidence` object for each configured exact test chat in the local live-targets.json. It must not be copied to another account, chat or unknown client build without verifying the visible composer and row ownership. No screenshots, message bodies, message IDs, or identifiers are published.

The following row selectors were observed in the authorized exact Telegram, VK and MAX test chat UI. In MAX all observed 30 row keys were unique and survived a reload; each held exactly one message wrapper. VK is virtualized. If a client changes markup, the harness fails rather than falling back to whole-page text. The composer selectors shown below are candidates: verify each uniquely visible composer in the actual configured chat before enabling. No credentials or target URLs belong in this documentation.

| Key | Telegram | VK | MAX |
| --- | --- | --- | --- |
| chat_selector | `.chat.active .bubbles-scrollable` | `.ConvoHistory__flow[role=list]` | `.windowChatScrollListContent` |
| message_selector | `.bubble[role=article][data-mid]` | `.VirtualScrollItem[data-itemkey]:has(.ConvoMessageWithoutBubble)` | `.item[data-window-chat-key]:has(.messageWrapper)` |
| message_id_attribute | `data-mid` | `data-itemkey` | `data-window-chat-key` |
| message_text_selector | `[data-message-text-source]` | `.MessageText` | `[data-message-markup]` |
| incoming_selector | `.is-in` | `section.ConvoStack:not(.ConvoStack--out) .VirtualScrollItem` | `.messageWrapper:not(.messageWrapper--isOut)` |
| outgoing_selector | `.is-out` | `section.ConvoStack--out .VirtualScrollItem` | `.messageWrapper--isOut` |
| message_item_selector | omit | omit | `.messageWrapper` |
| chat_peer_attribute | `data-peer-id` | omit | omit |
| composer_selector | `.input-message-input[contenteditable=true]` | `[contenteditable=true][role=textbox]` | `[contenteditable=true][role=textbox]` |

A text command requires the actual new outgoing row and a subsequent new incoming row, after the last retained pre-action message. Callback actions may also prove the incoming body changed on the exact selected card. Other edits, history resurfacing, button labels and unchanged bodies are not replies. Candidate nonce must match exactly. Audio still requires the existing new attachment and real playback progression/pause proof, additionally bound to a fresh incoming message after the before-rating action. No change to release acceptance gates.

These selectors and synthetic regression tests do not establish that the exact candidate has passed live acceptance. Repeat the full public and audio journey only after provisioning and authorization.
