"""Client wrapper for the Pronote integration."""

### Hotfix for python 3.13/3.14 https://github.com/bain3/pronotepy/pull/317#issuecomment-2523257656
import autoslot
import dis


def assignments_to_self(method) -> set:
    instance_var = next(iter(method.__code__.co_varnames), "self")
    instructions = list(dis.Bytecode(method))
    names = set()
    for i, inst in enumerate(instructions):
        if inst.opname == "STORE_ATTR" and i > 0:
            prev = instructions[i - 1]
            # Handle any LOAD_FAST variant (LOAD_FAST, LOAD_FAST_BORROW, etc.) or LOAD_DEREF
            is_load = "LOAD_FAST" in prev.opname or prev.opname == "LOAD_DEREF"
            if not is_load:
                continue
            if isinstance(prev.argval, tuple):
                # Combined instruction (e.g. LOAD_FAST_LOAD_FAST), self is in the tuple
                if instance_var in prev.argval:
                    names.add(inst.argval)
            elif prev.argval == instance_var:
                names.add(inst.argval)
    return names


autoslot.assignments_to_self = assignments_to_self
### End Hotfix

import pronotepy

### Hotfix for pronotepy 2.15.6 login on migrated PRONOTE instances
### https://github.com/delphiki/hass-pronote/issues/172
from . import pronotepy_hotfix  # noqa: F401
### End Hotfix

import json
import logging
import re

_LOGGER = logging.getLogger(__name__)

# Errors meaning Pronote rejected auth and not just server failures :
# - wrong password
# - expired token
# - invalid PIN
class AuthenticationFailed(Exception):
    """Pronote did not log us in (wrong password or revoked token)."""


AUTH_ERRORS = (
    pronotepy.exceptions.CryptoError,
    pronotepy.exceptions.MFAError,
    AuthenticationFailed,
)


class PronoteParentClient(pronotepy.ParentClient):
    # pronotepy raises KeyError('dataSec') instead of logged_in=False
    def __init__(self, *args, **kwargs):
        try:
            super().__init__(*args, **kwargs)
        except KeyError:
            if not getattr(self, "logged_in", True):
                raise AuthenticationFailed("parent login rejected") from None
            raise


def get_pronote_server_version(client) -> str:
    """Return the PRONOTE version of the instance, e.g. "2026.2.5.7".

    Read from the ``Server`` header of the last response received, which every
    PRONOTE response carries. Unlike ``versionPN``, it is available even when
    the login itself failed, which is when it is the most useful. Returns
    "unknown" when the header is missing (a reverse proxy may strip it).
    """
    try:
        server = client.communication.last_response.headers.get("Server", "")
    except AttributeError:
        return "unknown"

    match = re.search(r"PRONOTE\s+([\d.]+)", server)
    return match.group(1) if match else "unknown"


def disable_auto_relogin(client) -> None:
    """Stop pronotepy from reopening a session behind our back.

    ``ClientBase.post`` answers a PRONOTE error by logging in again and
    retrying, and ``ParentClient.post`` does so without even the
    ``_refreshing`` guard of its base class. Each login rotates the QR token,
    which the integration only persists at the end of a successful cycle — so
    one refused request in the middle of a cycle leaves the entry holding a
    spent token, unable to log in ever again. The user then has to delete the
    entry and scan a new QR code.

    A cycle already opens its own session, so a re-login inside it buys
    nothing. Replacing ``post`` with the same request minus the retry makes a
    refusal cost only that request.
    """
    def post(function_name, onglet=None, data=None):
        post_data = {}
        if onglet:
            signature = {"onglet": onglet}
            child = getattr(client, "_selected_child", None)
            if child is not None:
                signature["membre"] = {"N": child.id, "G": 4}
            post_data["Signature"] = signature
        if data:
            post_data["data"] = data
        return client.communication.post(function_name, post_data)

    client.post = post


def fetch_information_content_as_selected_child() -> None:
    """Ask for an information's content as the child whose page we asked for.

    Since pronotepy 2.15, ``Information.content()`` and ``.attachments()`` no
    longer read the item from the listing: they fetch it, one request each, and
    name the reader as ``client.info``. For a parent account that is the wrong
    person. ``client.info`` is built once at login from the parent's resource
    and ``set_child`` never rebuilds it, while the signature of the very same
    request names the selected child. PRONOTE answers that mismatch with
    "20 | La page a expiree (11)", and the refusal poisons the session for
    every request that follows in the cycle -- discussions included.

    Naming the selected child on both sides makes the request consistent. A
    student account has no selected child and keeps ``client.info``, which is
    the student, so it is unaffected.
    """
    def _fetch_content(self) -> None:
        if self._raw_content is not None:
            return

        client = self._client
        reader = getattr(client, "_selected_child", None) or client.info
        response = client.post(
            "PageActualites",
            8,
            {
                "actualite": {
                    "N": self.id,
                    "genrePublic": 4,
                    "public": {
                        "N": reader.id,
                        "G": 4,
                    },
                },
                "genreRequeteActualite": 1,
                "modeAffActu": 0,
            },
        )

        self._raw_content = response["dataSec"]["data"]["detailsActualite"][
            "listeQuestions"
        ]["V"]

    pronotepy.dataClasses.Information._fetch_content = _fetch_content


fetch_information_content_as_selected_child()


def get_pronote_client(data) -> pronotepy.Client | pronotepy.ParentClient | None:
    _LOGGER.debug(f"Coordinator uses connection: {data['connection_type']}")

    if data["connection_type"] == "qrcode":
        client = get_client_from_qr_code(data)
    else:
        client = get_client_from_username_password(data)

    if client is None:
        _LOGGER.warning("Client creation failed")
        return None

    disable_auto_relogin(client)
    _LOGGER.debug("Connected to PRONOTE %s", get_pronote_server_version(client))

    try:
        client.session_check()
    except Exception as e:
        _LOGGER.error("Session check failed: %s", e)

    return client


def get_client_from_username_password(
    data,
) -> pronotepy.Client | pronotepy.ParentClient | None:
    url = data["url"].split("?", 1)[0]
    url = re.sub(r"/[^/]+\.html$", "/", url)
    if not url.endswith("/"):
        url += "/"
    url = url + ("parent" if data["account_type"] == "parent" else "eleve") + ".html"

    ent = None
    if "ent" in data:
        ent = getattr(pronotepy.ent, data["ent"])

    if not ent:
        url += "?login=true"

    try:
        client = (
            PronoteParentClient
            if data["account_type"] == "parent"
            else pronotepy.Client
        )(
            pronote_url=url,
            username=data["username"],
            password=data["password"],
            account_pin=data.get("account_pin", None),
            device_name=data.get("device_name", None),
            client_identifier=data.get("client_identifier", None),
            ent=ent,
        )
        if not client.logged_in:
            raise AuthenticationFailed("username/password rejected")
        del ent
        del client.account_pin
        _LOGGER.info(client.info.name)
    except AUTH_ERRORS:
        raise
    except Exception as err:
        _LOGGER.critical(err)
        return None

    return client


def get_client_from_qr_code(data) -> pronotepy.Client | pronotepy.ParentClient | None:

    if "qr_code_json" in data:  # first login from QR Code JSON

        # login with qrcode json
        qr_code_json = json.loads(data["qr_code_json"])
        qr_code_pin = data["qr_code_pin"]
        uuid = data["qr_code_uuid"]

        # get the initial client using qr_code
        client = (
            PronoteParentClient
            if data["account_type"] == "parent"
            else pronotepy.Client
        ).qrcode_login(
            qr_code=qr_code_json,
            pin=qr_code_pin,
            uuid=uuid,
            account_pin=data.get("account_pin", None),
            client_identifier=data.get("client_identifier", None),
            device_name=data.get("device_name", None),
        )

        qr_code_url = client.pronote_url
        qr_code_username = client.username
        qr_code_password = client.password
        qr_code_uuid = client.uuid
        qr_code_account_pin = client.account_pin
        qr_code_device_name = client.device_name
        qr_code_client_identifier = client.client_identifier
    else:
        qr_code_url = data["qr_code_url"]
        qr_code_username = data["qr_code_username"]
        qr_code_password = data["qr_code_password"]
        qr_code_uuid = data.get("uuid", data["qr_code_uuid"])
        qr_code_account_pin = data.get("account_pin", None)
        qr_code_device_name = data.get("device_name", None)
        qr_code_client_identifier = data.get("client_identifier", None)

    _LOGGER.info("Coordinator uses qr_code_username: %s", qr_code_username)

    client = (
        PronoteParentClient if data["account_type"] == "parent" else pronotepy.Client
    ).token_login(
        pronote_url=qr_code_url,
        username=qr_code_username,
        password=qr_code_password,
        uuid=qr_code_uuid,
        account_pin=qr_code_account_pin,
        device_name=qr_code_device_name,
        client_identifier=qr_code_client_identifier,
    )
    if not client.logged_in:
        raise AuthenticationFailed("QR/token login rejected")
    return client


def get_day_start_at(lessons):
    day_start_at = None

    if lessons is not None:
        for lesson in lessons:
            if not lesson.canceled:
                day_start_at = lesson.start
                break

    return day_start_at
