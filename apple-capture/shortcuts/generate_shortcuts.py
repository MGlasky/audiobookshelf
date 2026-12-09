#!/usr/bin/env python3
"""Generate the OD-14 Wave 2 iPhone shortcut plists (apple-capture/shortcuts/).

Outputs three unsigned .plist shortcut definitions:

- capture-thought.plist      — dictate → POST /capture type=thought
- voice-memo-to-brain.plist  — record → on-device transcribe → POST type=transcript,
                               transcription failure → POST type=audio-fallback
- ask-blobert.plist          — dictate → Open WebUI chat completions (Blobert) → Speak Text

Contracts implemented (do not drift from these without checking the source):
- deposit_shim/capture.py (W1, PR #5): POST /capture, Authorization: Bearer,
  flat-string JSON bodies, types thought/transcript/audio-fallback,
  sources siri / siri-voice-memo, idempotency_key required.
- Open WebUI /api/chat/completions: Authorization: Bearer sk-…; parent_id=null
  (literal JSON null) makes the server create and persist a new chat — that is
  the readable-trail requirement for the W2 gate. Native Shortcuts JSON bodies
  cannot express null, so ask-blobert builds the body in a Text action with the
  dictated question sanitized (quotes/backslashes) before embedding.

Secrets: no token value ever appears here. Each shortcut carries a placeholder
Text action ("PASTE_…_HERE") that Mike fills once on-device after import.

Run:  python3 generate_shortcuts.py  (writes the three plists next to itself)

Token-string shape: every WFTextTokenString serializes Value as a dict
(attachmentsByRange + string), never a raw string — WorkflowKit requires the
dict form when signing/importing (see literal() and token_string()).
"""

from __future__ import annotations

import plistlib
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Current live publish (W1): tailnet-IP bind, plain HTTP on the tailnet.
# After Mike's `sudo tailscale serve --bg --https=8447 http://127.0.0.1:9001`
# lands, the URL action is swapped on-device for
# https://minas-morgul.tailb0bb5d.ts.net:8447/capture (see INSTALL.md).
CAPTURE_URL = "http://100.124.100.55:9001/capture"
WEBUI_CHAT_URL = "http://100.124.100.55:8080/api/chat/completions"

TOKEN_PLACEHOLDER = "PASTE_YOUR_CAPTURE_TOKEN_HERE"
BLOBERT_KEY_PLACEHOLDER = "PASTE_YOUR_BLOBERT_API_KEY_HERE"


def _uid() -> str:
    return str(uuid.uuid4()).upper()


def literal(text: str) -> dict:
    """A WFTextTokenString with no attachments.

    Value must be a dict ({"attachmentsByRange": {}, "string": text}) —
    WorkflowKit rejects a raw-string Value (NSInvalidArgumentException in
    WFVariableString at sign/import time); this is the shape real exports use.
    """
    return {
        "Value": {"attachmentsByRange": {}, "string": text},
        "WFSerializationType": "WFTextTokenString",
    }


def token_string(output_uuid: str, output_name: str, prefix: str = "", suffix: str = "") -> dict:
    """A WFTextTokenString embedding one action output (the ￼ placeholder)."""
    return {
        "Value": {
            "attachmentsByRange": {
                f"{{{len(prefix)}, 1}}": {
                    "OutputUUID": output_uuid,
                    "OutputName": output_name,
                    "Type": "ActionOutput",
                }
            },
            "string": f"{prefix}\ufffc{suffix}",
        },
        "WFSerializationType": "WFTextTokenString",
    }


def attachment(output_uuid: str, output_name: str) -> dict:
    """A bare WFTextTokenAttachment (pass an action output as a value)."""
    return {
        "Value": {
            "OutputUUID": output_uuid,
            "OutputName": output_name,
            "Type": "ActionOutput",
        },
        "WFSerializationType": "WFTextTokenAttachment",
    }


def dict_items(pairs: list[tuple[dict, dict]]) -> dict:
    """WFDictionaryFieldValue serialization for headers and JSON bodies."""
    return {
        "Value": {
            "WFDictionaryFieldValueItems": [
                {"WFItemType": 0, "WFKey": k, "WFValue": v} for k, v in pairs
            ]
        },
        "WFSerializationType": "WFDictionaryFieldValue",
    }


def action(identifier: str, params: dict | None = None) -> dict:
    return {
        "WFWorkflowActionIdentifier": identifier,
        "WFWorkflowActionParameters": params or {},
    }


def text_action(body: dict, *, uuid: str, name: str = "Text") -> dict:
    return action(
        "is.workflow.actions.gettext",
        {"UUID": uuid, "CustomOutputName": name, "WFTextActionText": body},
    )


def comment_action(text: str) -> dict:
    return action("is.workflow.actions.comment", {"WFCommentActionText": text})


def named(value: dict, uuid: str, name: str) -> dict:
    """Attach UUID + CustomOutputName to an action's parameter dict."""
    value["UUID"] = uuid
    value["CustomOutputName"] = name
    return value


def post_json(url_uuid: str, headers: list[tuple[dict, dict]], json_pairs: list[tuple[dict, dict]], *, uuid: str, url_output_name: str = "Capture URL") -> dict:
    """Get Contents of URL: POST with a native JSON body (flat string map)."""
    return action(
        "is.workflow.actions.downloadurl",
        {
            "UUID": uuid,
            "CustomOutputName": "Response",
            "WFURL": token_string(url_uuid, url_output_name),
            "WFHTTPMethod": "POST",
            "WFHTTPHeaders": dict_items(headers),
            "WFHTTPBodyType": "JSON",
            "WFJSONValues": dict_items(json_pairs),
        },
    )


def post_raw(url_uuid: str, headers: list[tuple[dict, dict]], raw_uuid: str, raw_name: str, *, uuid: str, url_output_name: str = "Capture URL") -> dict:
    """Get Contents of URL: POST whose File-type body carries a Text output."""
    return action(
        "is.workflow.actions.downloadurl",
        {
            "UUID": uuid,
            "CustomOutputName": "Response",
            "WFURL": token_string(url_uuid, url_output_name),
            "WFHTTPMethod": "POST",
            "WFHTTPHeaders": dict_items(headers),
            "WFHTTPBodyType": "File",
            "WFRequestVariable": token_string(raw_uuid, raw_name),
        },
    )


def capture_headers(token_uuid: str) -> list[tuple[dict, dict]]:
    return [
        (literal("Authorization"), token_string(token_uuid, "Capture Token", prefix="Bearer ")),
        (literal("Content-Type"), literal("application/json")),
    ]


def capture_common(comment: str) -> tuple[list[dict], str, str, str, str]:
    """Setup actions shared by the two /capture shortcuts.

    Returns (actions, url_uuid, token_uuid, iso_uuid, key_uuid).
    """
    url_uuid, token_uuid, now_uuid = _uid(), _uid(), _uid()
    iso_uuid, stamp_uuid, rand_uuid, key_uuid = _uid(), _uid(), _uid(), _uid()
    actions = [
        comment_action(comment),
        text_action(literal(CAPTURE_URL), uuid=url_uuid, name="Capture URL"),
        text_action(literal(TOKEN_PLACEHOLDER), uuid=token_uuid, name="Capture Token"),
        action(
            "is.workflow.actions.date",
            named({"WFDateActionMode": "Current Date"}, now_uuid, "Now"),
        ),
        action(
            "is.workflow.actions.format.date",
            named(
                {
                    "WFDateFormatStyle": "Custom",
                    "WFDateFormat": "yyyy-MM-dd'T'HH:mm:ssZZZZZ",
                    "WFInput": attachment(now_uuid, "Now"),
                },
                iso_uuid,
                "Captured At",
            ),
        ),
        action(
            "is.workflow.actions.format.date",
            named(
                {
                    "WFDateFormatStyle": "Custom",
                    "WFDateFormat": "yyyyMMddHHmmss",
                    "WFInput": attachment(now_uuid, "Now"),
                },
                stamp_uuid,
                "Stamp",
            ),
        ),
        action(
            "is.workflow.actions.number.random",
            named({"WFRandomNumberMinimum": 0, "WFRandomNumberMaximum": 99999}, rand_uuid, "Random"),
        ),
        # idempotency_key: stamp-random (no native UUID action on iOS; unique
        # enough per capture and human-sortable in shim logs).
        text_action(
            {
                "Value": {
                    "attachmentsByRange": {
                        "{0, 1}": {"OutputUUID": stamp_uuid, "OutputName": "Stamp", "Type": "ActionOutput"},
                        "{2, 1}": {"OutputUUID": rand_uuid, "OutputName": "Random", "Type": "ActionOutput"},
                    },
                    "string": "\ufffc-\ufffc",
                },
                "WFSerializationType": "WFTextTokenString",
            },
            uuid=key_uuid,
            name="Idempotency Key",
        ),
    ]
    return actions, url_uuid, token_uuid, iso_uuid, key_uuid


def notify(title: str, body: dict) -> dict:
    return action(
        "is.workflow.actions.notification",
        {"WFNotificationActionTitle": literal(title), "WFNotificationActionBody": body},
    )


def build_capture_thought() -> dict:
    head, url_uuid, token_uuid, iso_uuid, key_uuid = capture_common(
        "OD-14 W2 · Capture Thought — dictates a thought and POSTs it to the "
        "second-brain /capture route (tailnet-only, bearer-gated). Setup: paste "
        "your capture token into the Capture Token action. Suggested Siri "
        "phrase: \u201cHey Siri, capture a thought\u201d."
    )
    dictate_uuid, post_uuid, status_uuid = _uid(), _uid(), _uid()
    body_pairs = [
        (literal("source"), literal("siri")),
        (literal("type"), literal("thought")),
        (literal("created_at"), token_string(iso_uuid, "Captured At")),
        (literal("text"), token_string(dictate_uuid, "Dictated Text")),
        (literal("idempotency_key"), token_string(key_uuid, "Idempotency Key")),
    ]
    workflow_actions = [
        *head,
        action(
            "is.workflow.actions.dictatetext",
            named({}, dictate_uuid, "Dictated Text"),
        ),
        post_json(url_uuid, capture_headers(token_uuid), body_pairs, uuid=post_uuid),
        action(
            "is.workflow.actions.getvalueforkey",
            named(
                {
                    "WFInput": attachment(post_uuid, "Response"),
                    "WFDictionaryKey": literal("status"),
                    "WFGetDictionaryValueType": "Value",
                },
                status_uuid,
                "status",
            ),
        ),
        notify("Brain", token_string(status_uuid, "status", prefix="Thought captured: ")),
    ]
    return _wrap(workflow_actions)


def build_voice_memo() -> dict:
    head, url_uuid, token_uuid, iso_uuid, key_uuid = capture_common(
        "OD-14 W2 · Voice Memo to Brain — records audio, transcribes it "
        "on-device, and deposits the transcript into the watched root; if "
        "transcription produces nothing, parks the audio as audio-fallback. "
        "Setup: paste your capture token into the Capture Token action. "
        "Suggested Siri phrase: \u201cHey Siri, remember this\u201d."
    )
    record_uuid, transcribe_uuid = _uid(), _uid()
    group_uuid = _uid()
    b64_uuid = _uid()
    post_t_uuid, post_a_uuid = _uid(), _uid()
    status_t_uuid, status_a_uuid = _uid(), _uid()

    transcript_pairs = [
        (literal("source"), literal("siri-voice-memo")),
        (literal("type"), literal("transcript")),
        (literal("created_at"), token_string(iso_uuid, "Captured At")),
        (literal("text"), attachment(transcribe_uuid, "Transcribed Text")),
        (literal("idempotency_key"), token_string(key_uuid, "Idempotency Key")),
    ]
    audio_pairs = [
        (literal("source"), literal("siri-voice-memo")),
        (literal("type"), literal("audio-fallback")),
        (literal("created_at"), token_string(iso_uuid, "Captured At")),
        (literal("audio_base64"), token_string(b64_uuid, "Audio Base64")),
        (literal("filename"), literal("voice-memo.m4a")),
        (literal("idempotency_key"), token_string(key_uuid, "Idempotency Key")),
    ]
    workflow_actions = [
        *head,
        action("is.workflow.actions.recordaudio", named({}, record_uuid, "Recorded Audio")),
        action(
            "com.apple.ShortcutsActions.TranscribeAudioAction",
            named({"audio": attachment(record_uuid, "Recorded Audio")}, transcribe_uuid, "Transcribed Text"),
        ),
        action(
            "is.workflow.actions.conditional",
            {
                "WFControlFlowMode": 0,
                "WFCondition": 999,  # has any value
                "WFInput": attachment(transcribe_uuid, "Transcribed Text"),
                "GroupingIdentifier": group_uuid,
            },
        ),
        # Then: deposit the transcript (shim renders canonical markdown).
        post_json(url_uuid, capture_headers(token_uuid), transcript_pairs, uuid=post_t_uuid),
        action(
            "is.workflow.actions.getvalueforkey",
            named(
                {
                    "WFInput": attachment(post_t_uuid, "Response"),
                    "WFDictionaryKey": literal("status"),
                    "WFGetDictionaryValueType": "Value",
                },
                status_t_uuid,
                "status",
            ),
        ),
        notify("Brain", token_string(status_t_uuid, "status", prefix="Memo deposited: ")),
        action("is.workflow.actions.conditional", {"WFControlFlowMode": 1, "GroupingIdentifier": group_uuid}),
        # Otherwise: park the audio for the deferred transcription engine.
        action(
            "is.workflow.actions.base64encode",
            named(
                {"WFEncodeMode": "Encode", "WFInput": attachment(record_uuid, "Recorded Audio")},
                b64_uuid,
                "Audio Base64",
            ),
        ),
        post_json(url_uuid, capture_headers(token_uuid), audio_pairs, uuid=post_a_uuid),
        action(
            "is.workflow.actions.getvalueforkey",
            named(
                {
                    "WFInput": attachment(post_a_uuid, "Response"),
                    "WFDictionaryKey": literal("status"),
                    "WFGetDictionaryValueType": "Value",
                },
                status_a_uuid,
                "status",
            ),
        ),
        notify("Brain", token_string(status_a_uuid, "status", prefix="Audio parked: ")),
        action("is.workflow.actions.conditional", {"WFControlFlowMode": 2, "GroupingIdentifier": group_uuid}),
    ]
    return _wrap(workflow_actions)


def build_ask_blobert() -> dict:
    url_uuid, key_uuid, dictate_uuid, clean1_uuid, clean2_uuid = _uid(), _uid(), _uid(), _uid(), _uid()
    body_uuid, post_uuid = _uid(), _uid()
    choices_uuid, first_uuid, message_uuid, answer_uuid = _uid(), _uid(), _uid(), _uid()

    # Hand-built JSON: parent_id must be literal null (native JSON bodies
    # cannot express it). The dictated question is sanitized (quotes →
    # apostrophes, backslashes → slashes) before embedding, so the JSON
    # string cannot be broken by dictation.
    prefix = '{"model":"blobert","parent_id":null,"stream":false,"messages":[{"role":"user","content":"'
    body = {
        "Value": {
            "attachmentsByRange": {
                f"{{{len(prefix)}, 1}}": {
                    "OutputUUID": clean2_uuid,
                    "OutputName": "Safe Question",
                    "Type": "ActionOutput",
                }
            },
            "string": f'{prefix}\ufffc"}}' + "]}",
        },
        "WFSerializationType": "WFTextTokenString",
    }
    workflow_actions = [
        comment_action(
            "OD-14 W2 · Ask Blobert — dictates a question, asks the Blobert "
            "recall model through Open WebUI on the tailnet, and speaks the "
            "answer. The exchange is saved in Open WebUI chat history. Setup: "
            "paste the recall-only API key into the Blobert API Key action. "
            "Suggested Siri phrase: \u201cHey Siri, ask Blobert\u201d."
        ),
        text_action(literal(WEBUI_CHAT_URL), uuid=url_uuid, name="WebUI URL"),
        text_action(literal(BLOBERT_KEY_PLACEHOLDER), uuid=key_uuid, name="Blobert API Key"),
        action("is.workflow.actions.dictatetext", named({}, dictate_uuid, "Dictated Text")),
        action(
            "is.workflow.actions.text.replace",
            named(
                {
                    "WFInput": attachment(dictate_uuid, "Dictated Text"),
                    "WFReplaceTextFind": literal('"'),
                    "WFReplaceTextReplace": literal("'"),
                    "WFReplaceTextRegularExpression": False,
                },
                clean1_uuid,
                "No Quotes",
            ),
        ),
        action(
            "is.workflow.actions.text.replace",
            named(
                {
                    "WFInput": attachment(clean1_uuid, "No Quotes"),
                    "WFReplaceTextFind": literal("\\"),
                    "WFReplaceTextReplace": literal("/"),
                    "WFReplaceTextRegularExpression": False,
                },
                clean2_uuid,
                "Safe Question",
            ),
        ),
        text_action(body, uuid=body_uuid, name="Request Body"),
        post_raw(
            url_uuid,
            [
                (literal("Authorization"), token_string(key_uuid, "Blobert API Key", prefix="Bearer ")),
                (literal("Content-Type"), literal("application/json")),
            ],
            body_uuid,
            "Request Body",
            uuid=post_uuid,
            url_output_name="WebUI URL",
        ),
        action(
            "is.workflow.actions.getvalueforkey",
            named(
                {
                    "WFInput": attachment(post_uuid, "Response"),
                    "WFDictionaryKey": literal("choices"),
                    "WFGetDictionaryValueType": "Value",
                },
                choices_uuid,
                "Choices",
            ),
        ),
        action(
            "is.workflow.actions.getitemfromlist",
            named(
                {"WFInput": attachment(choices_uuid, "Choices"), "WFItemSpecifier": "First Item"},
                first_uuid,
                "First Item",
            ),
        ),
        action(
            "is.workflow.actions.getvalueforkey",
            named(
                {
                    "WFInput": attachment(first_uuid, "First Item"),
                    "WFDictionaryKey": literal("message"),
                    "WFGetDictionaryValueType": "Value",
                },
                message_uuid,
                "Message",
            ),
        ),
        action(
            "is.workflow.actions.getvalueforkey",
            named(
                {
                    "WFInput": attachment(message_uuid, "Message"),
                    "WFDictionaryKey": literal("content"),
                    "WFGetDictionaryValueType": "Value",
                },
                answer_uuid,
                "Answer",
            ),
        ),
        action("is.workflow.actions.speaktext", {"WFInput": attachment(answer_uuid, "Answer")}),
    ]
    return _wrap(workflow_actions)


def _wrap(actions: list[dict]) -> dict:
    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "1146.14",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 6, "WFWorkflowIconGlyphNumber": 59511},
        "WFWorkflowImportQuestions": [],
        "WFWorkflowInputContentItemClasses": [
            "WFAppStoreAppContentItem",
            "WFArticleContentItem",
            "WFContactContentItem",
            "WFDateContentItem",
            "WFEmailAddressContentItem",
            "WFFolderContentItem",
            "WFGenericFileContentItem",
            "WFImageContentItem",
            "WFiTunesProductContentItem",
            "WFLocationContentItem",
            "WFDCMapsLinkContentItem",
            "WFAVAssetContentItem",
            "WFPDFContentItem",
            "WFPhoneNumberContentItem",
            "WFRichTextContentItem",
            "WFSafariWebPageContentItem",
            "WFStringContentItem",
            "WFURLContentItem",
        ],
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowTypes": [],
    }


def main() -> None:
    targets = {
        "capture-thought.plist": build_capture_thought,
        "voice-memo-to-brain.plist": build_voice_memo,
        "ask-blobert.plist": build_ask_blobert,
    }
    for name, builder in targets.items():
        path = HERE / name
        with open(path, "wb") as fh:
            plistlib.dump(builder(), fh, sort_keys=False)
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
