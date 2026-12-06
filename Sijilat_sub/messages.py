"""
Plain-language error messages for people who are not technical.

The dialog shows what happened and what to do next. The technical details still go to the log box and the
run log, so support can see them. No dialog ever shows raw Python text, file paths inside the app's own
code, or web-page selectors.
"""
import errno

import appdirs_local
import context

_current = "starting"
_listeners: list = []

# The names of the app's buttons, used in every message that tells a person what to press
START_BUTTON = "Start filing"
SIGNED_IN_BUTTON = "I've signed in"


def add_listener(callback) -> None:
    """
    callback(description) is called on every step (the window uses it to show progress). It runs on the thread
    that recorded the step; context.current_tag() there tells which report (None in single-file mode).
    """
    _listeners.append(callback)


def step(description: str) -> None:
    """
    Records what the app is doing now, e.g. 'filling the balance sheet', for error messages and progress.
    Inside a report's binding (context.job, used by the batch) the step is kept for that report only, so a
    report being read in the background never changes the step named for the report being filed.
    """
    global _current
    if not context.set_step(description):
        _current = description
    print(f"\n--- {description[0].upper()}{description[1:]} ---")
    for callback in list(_listeners):
        try:
            callback(description)
        except Exception as e:  # noqa: BLE001 - showing progress must never stop a filing
            print(f"[DETAIL] Progress display error: {e}")


def current_step() -> str:
    """The step of the report bound to this thread, else the single-file (global) step."""
    bound = context.current_step()
    return bound if bound is not None else _current


RETRY = "Then press 'Start filing' again. The app carries on from the page Sijilat is showing."
TRY_AGAIN = "Press 'Start filing' to try again."

# Steps that happen before Sijilat is touched: "carries on from the page Sijilat is showing" would be wrong there
_LOCAL_STEPS = ("starting", "reading", "checking")

NOT_WRITABLE_TITLE = "The app cannot save its work here"
SYNCED_TITLE = "Please move the program folder"


def not_writable_text() -> str:
    """Start-up message when the program folder cannot be written to (e.g. it is under Program Files)."""
    return ("This copy of the app is in a folder it cannot save to:\n"
            f"{appdirs_local.program_dir()}\n\n"
            "Move the whole program folder to your Documents folder or to C:\\SijilatAssistant, "
            "and open the app from there.")


def synced_text(kind: str) -> str:
    """One-time start-up notice when the program folder is in OneDrive or on a network drive."""
    where = "a OneDrive folder" if kind == "OneDrive" else "a network drive"
    return (f"This program is in {where}:\n{appdirs_local.program_dir()}\n\n"
            "Your Sijilat sign-in and copies of client files are kept in the program folder, so they would "
            "be copied there too, and saving can fail while the folder is being synced.\n\n"
            "Please move the whole program folder to, for example, C:\\SijilatAssistant and open the app "
            "from there. You can carry on for now.")


def _retry_advice(doing: str) -> str:
    """RETRY only once Sijilat is involved; before that, a plain 'try again'."""
    return TRY_AGAIN if doing.startswith(_LOCAL_STEPS) else RETRY


def _chain(error: BaseException) -> list[BaseException]:
    """The error and the errors it was raised from (a library often wraps the real cause)."""
    seen: list[BaseException] = []
    while error is not None and error not in seen and len(seen) < 6:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return seen


def _is_no_internet(errors: list[BaseException]) -> bool:
    for e in errors:
        low = str(e).lower()
        if type(e).__module__.startswith(("httpx", "httpcore")) and type(e).__name__ in ("ConnectError", "ConnectTimeout"):
            return True
        if "getaddrinfo" in low or "connecterror" in low or "name or service not known" in low:
            return True
    return False


def _is_service_timeout(errors: list[BaseException]) -> bool:
    """The reading service took too long to answer (httpx ReadTimeout and friends)."""
    return any(type(e).__module__.startswith(("httpx", "httpcore")) and type(e).__name__.endswith("Timeout")
               for e in errors)


def _is_bad_key(errors: list[BaseException]) -> bool:
    for e in errors:
        low = str(e).lower()
        if "api key not valid" in low or "api_key_invalid" in low or "api key expired" in low:
            return True
        if "permission_denied" in low:
            return True
        if type(e).__module__.startswith("google.genai"):
            code = getattr(e, "code", None)
            if code in (401, 403) or (code == 400 and "api key" in low):
                return True
    return False


def _save_problem(errors: list[BaseException]) -> OSError | None:
    """An OSError on a file in the app's data folder, or any PermissionError (the app could not save)."""
    for e in errors:
        if isinstance(e, OSError) and (appdirs_local.is_data_path(e.filename) or appdirs_local.is_data_path(e.filename2)):
            return e
    for e in errors:
        if isinstance(e, PermissionError):
            return e
    return None


def _is_disk_full(errors: list[BaseException]) -> bool:
    return any(isinstance(e, OSError) and (e.errno == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112))
               for e in errors)


def explain(error: BaseException) -> tuple[str, str]:
    """Returns (title, message) for the error dialog."""
    text = str(error)
    low = text.lower()
    name = type(error).__name__
    errors = _chain(error)
    # The step the error happened in (it may have left its report's binding already), else this thread's step
    doing = context.error_step(error) or current_step()

    if name == "UserMessage":  # already written for people
        return ("Cannot continue", text)
    if "logged out" in low or "session has expired" in low:
        return ("Please sign in to Sijilat again",
                "Sijilat has signed you out of the automation browser window.\n\n"
                "Sign in again with eKey in that window. " + RETRY)
    if "has been closed" in low or "target closed" in low or "browser has been disconnected" in low:
        return ("The Sijilat window was closed",
                "The browser window the app was using has been closed.\n\n"
                "Press 'Start filing' again to open a new one, and sign in with eKey.")
    if "not found. looked in" in low or ("not found" in low and "chrome" in low):
        return ("Browser not installed",
                "The chosen browser is not installed on this computer.\n\nChoose another browser (for example "
                "Microsoft Edge) and try again.")
    if "gemini_api_key" in low:
        return ("The app is not set up yet",
                "The app's reading key is missing, so it cannot read this document.\n\n"
                f"The key belongs in this file:\n{appdirs_local.env_file()}\n\n"
                "Ask whoever installed the app to put the key file there, then try again.")
    if _is_bad_key(errors):
        return ("The app's reading key is not valid",
                "The service that reads the document did not accept the app's key. It may be wrong or expired.\n\n"
                f"Ask whoever installed the app to check the key in:\n{appdirs_local.env_file()}")
    if _is_no_internet(errors):
        return ("No internet connection",
                f"The app could not reach the internet while {doing}.\n\n"
                "Check the internet connection. " + _retry_advice(doing))
    if _is_service_timeout(errors):
        return ("The reading service did not answer",
                f"The service that reads the document took too long to answer while {doing}.\n\n"
                "Check the internet connection, wait a minute, and try again.")
    if "gemini models temporarily unavailable" in low or "resource_exhausted" in low or " 429" in low:
        return ("The reading service is busy",
                "The service that reads the document is busy right now.\n\nWait a minute and try again.")
    if _is_disk_full(errors):
        return ("The computer's disk is full",
                "The app could not save its work because the disk is full.\n\n"
                "Free some space (for example empty the Recycle Bin), then try again.")
    save_error = _save_problem(errors)
    if save_error is not None:
        if appdirs_local.is_data_path(save_error.filename) or appdirs_local.is_data_path(save_error.filename2):
            return ("The app cannot save its work",
                    "The app could not save a file in its own data folder. The folder may be read-only, or a "
                    "file in it may be in use by another program (for example OneDrive or antivirus).\n\n"
                    "Close other programs and try again. If it keeps happening, move the whole program folder "
                    "to your Documents folder or to C:\\SijilatAssistant and open the app from there.")
        return ("A file could not be opened",
                "The app could not open a file it needs. It may be open in another program.\n\n"
                "Close the file in other programs and try again.")
    if "net::err_" in low or ("page.goto" in low and "err_" in low):
        return ("Sijilat did not load",
                f"A Sijilat page did not finish loading while {doing}.\n\n"
                "Check the internet connection and that Sijilat is open in the automation browser window. " + RETRY)
    # Playwright's TimeoutError; Python's own TimeoutError (an OSError, e.g. a network socket) is not Sijilat's
    if (name == "TimeoutError" and not isinstance(error, OSError)) or ("timeout" in low and "exceeded" in low):
        return ("Sijilat did not respond in time",
                f"While {doing}, Sijilat did not show what the app expected in time.\n\n"
                "Look at the Sijilat window: if a message is showing, read it and close it. " + RETRY)
    if isinstance(error, FileNotFoundError):
        missing = error.filename or "(unknown file)"
        return ("File not found", f"The app could not find a file it needs:\n{missing}\n\n" + _retry_advice(doing))
    return ("Something went wrong",
            f"The app stopped unexpectedly while {doing}.\n\n"
            "The technical details are in the log at the bottom of the window, for whoever looks after the app. "
            + _retry_advice(doing))


class UserMessage(Exception):
    """An error whose text is already written for the person using the app."""
