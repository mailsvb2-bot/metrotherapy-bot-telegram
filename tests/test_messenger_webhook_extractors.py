from runtime.messenger_payloads import extract_max_message, extract_vk_message


def test_extract_vk_message():
    payload = {'type': 'message_new', 'object': {'message': {'from_id': 42, 'text': 'start'}}}
    extracted = extract_vk_message(payload)
    assert extracted is not None
    assert extracted['user_id'] == 42
    assert extracted['text'] == 'start'


def test_extract_max_message():
    payload = {
        'update_type': 'message_created',
        'message': {
            'sender': {'user_id': 77, 'first_name': 'Max'},
            'body': {'text': '/platform vk'},
        },
    }
    extracted = extract_max_message(payload)
    assert extracted is not None
    assert extracted['user_id'] == 77
    assert extracted['text'] == '/platform vk'


def test_extract_max_bot_started_prefers_user_id_over_dialog_chat_id():
    payload = {
        'update_type': 'bot_started',
        'timestamp': 1_793_000_000_000,
        'chat_id': 990001,
        'user': {
            'user_id': 920001,
            'first_name': 'Иван',
            'username': 'ivan_test',
        },
        'payload': 'site',
    }
    extracted = extract_max_message(payload)
    assert extracted is not None
    assert extracted['user_id'] == 920001
    assert extracted['external_user_id'] == '920001'
    assert extracted['text'] == 'site'
