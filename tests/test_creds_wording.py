"""Missing-credential lines read as sentences and name the current command
(the 1.26.0 user-flow walk saw "monitor needs vapi an API key" and a
`scan --from vapi` refusal that named the retired `vapi health`)."""
from hotato import healthcmd


def test_scan_from_refusal_names_scan_not_the_retired_command():
    msg = healthcmd.missing_key_message("vapi")
    assert msg.startswith("hotato scan --from vapi needs a Vapi API key: ")
    assert "vapi health" not in msg
