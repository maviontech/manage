import logging
import re
from base64 import b64encode
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings


logger = logging.getLogger("project_management")


def send_password_change_sms(phone, *, changed):
    """Send the result to a profile number, when SMS delivery is configured."""
    account_sid = settings.TWILIO_ACCOUNT_SID
    api_key = settings.TWILIO_API_KEY
    api_secret = settings.TWILIO_API_SECRET
    service_sid = settings.TWILIO_MESSAGING_SERVICE_SID
    if not (phone and account_sid and api_key and api_secret and service_sid):
        return

    recipient = re.sub(r"[\s().-]", "", phone)
    if not re.fullmatch(r"\+[1-9][0-9]{1,14}", recipient):
        return

    body = (
        "Your Trackline password was changed successfully."
        if changed
        else "Your Trackline password was not changed."
    )
    credentials = b64encode(f"{api_key}:{api_secret}".encode("utf-8")).decode("ascii")
    request = Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json",
        data=urlencode({"To": recipient, "MessagingServiceSid": service_sid, "Body": body}).encode("ascii"),
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=5):
            pass
    except HTTPError as error:
        logger.warning("Twilio rejected the password change SMS (HTTP %d)", error.code)
        error.close()
    except (OSError, HTTPException):
        logger.warning("Could not reach Twilio to send the password change SMS")
