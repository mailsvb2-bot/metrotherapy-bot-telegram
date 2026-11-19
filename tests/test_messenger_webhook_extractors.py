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


def test_max_score_button_one_two_preserved_without_external_pending_lookup(monkeypatch):
    # Linked MAX user id differs from canonical id; pending score state is
    # stored under the canonical identity, not the MAX account number.
    from runtime import messenger_payloads
    monkeypatch.setattr(messenger_payloads, "_has_pending_score_context", lambda _uid: False)
    for number in ("1", "2"):
        extracted = extract_max_message({
            "update_type": "message_created",
            "message": {"sender": {"user_id": 201126430}, "body": {"text": number}},
        })
        assert extracted is not None
        assert extracted["text"] == number


def test_vk_score_button_one_two_preserved_without_external_pending_lookup(monkeypatch):
    from runtime import messenger_payloads
    monkeypatch.setattr(messenger_payloads, "_has_pending_score_context", lambda _uid: False)
    for number in ("1", "2"):
        extracted = extract_vk_message({
            "type": "message_new", "object": {"message": {"from_id": 201126430, "text": number}}
        })
        assert extracted is not None
        assert extracted["text"] == number


def test_max_demo_button_explicit_command_still_routes(monkeypatch):
    from runtime import messenger_payloads
    monkeypatch.setattr(messenger_payloads, "_has_pending_score_context", lambda _uid: False)
    extracted = extract_max_message({
        "update_type": "message_created",
        "message": {
            "sender": {"user_id": 201126430},
            "body": {"text": "🌙 Практика на вечер / домой", "payload": {"command": "demo_home"}},
        },
    })
    assert extracted is not None
    assert extracted["text"] == "demo_home"
