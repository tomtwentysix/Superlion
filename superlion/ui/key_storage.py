from gi.repository import Adw


def offer_file(parent, message, save_in_file):
    """Ask whether to keep a key in a file because the keyring could not store it."""
    dialog = Adw.AlertDialog(
        heading="Keyring Not Available",
        body=f"The key could not be saved to your keyring: {message}\n\n"
             "It can be kept in a file in Superlion's settings folder instead. "
             "Only your account can read it, but it is not encrypted.",
    )
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("file", "Save in File")
    dialog.set_response_appearance("file", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.connect("response", lambda _d, response: save_in_file() if response == "file" else None)
    dialog.present(parent)
