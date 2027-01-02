"""Settings -> Account and subscription: what the website's account page says
about the plan, read only.

GET User -> userSubscriptionType "Subscription" (billed by Starz or an app
store) or "Affiliate" (a TV provider or partner). For the first kind the
website then asks GET StoreUser/AccountDetails. The fields used here are the
ones the site's own code reads (docs/recon.md, "Account details"); no capture
of a signed-in answer exists, so every one is optional and a missing one just
leaves its line out. Card and billing details in the answer are never read,
and nothing of it is logged.
"""

import re
import time

# storeSubscriptionState values (website enum) -> string id
STATES = {"Subscribed": 32184, "Cancelling": 32185, "Dunning": 32186,
          "Paused": 32187, "Expired": 32188, "Suspended": 32189,
          "Pending": 32190, "Processing": 32190, "Receiptless": 32191}
# subscriptionType values that mean Starz bills the account itself
DIRECT = ("Recurly", "Stripe")
ENDED = ("Cancelling", "Expired", "Suspended")


def _dict(value):
    return value if isinstance(value, dict) else {}


def local_date(text, date_format):
    """An ISO time as a date in Kodi's format, or "" when it is not one.
    (Not strptime: it fails on a second run inside Kodi.)"""
    found = re.match(r"(\d{4})-(\d\d)-(\d\d)", str(text or ""))
    if not found:
        return ""
    year, month, day = (int(n) for n in found.groups())
    try:
        return time.strftime(date_format, time.struct_time((year, month, day, 0, 0, 0, 0, 1, -1)))
    except ValueError:
        return ""


def _price(value):
    try:
        price = float(value)
    except (TypeError, ValueError):
        return ""
    return "%.2f" % price if price > 0 else ""


def lines(user, details, email, devices, L, date_format):
    """[(label, text)] for the screen. devices: how many, or None if unknown"""
    user, details = _dict(user), _dict(details)
    now = _dict(details.get("subscriptionInfo"))
    # As the website: without a current plan, the previous one's provider
    info = now if now.get("subscriptionName") else (
        _dict(details.get("previousSubscriptionInfo")) or now)
    kind = details.get("subscriptionType")
    state = details.get("storeSubscriptionState")
    if state == "Subscribed" and (now.get("canceledAt") or details.get("cancelledAt")):
        state = "Cancelling"            # paid until the end date, not renewed
    out = []

    def add(label, text):
        if text:
            out.append((L(label), str(text)))

    add(32192, email)
    if user.get("userSubscriptionType") == "Affiliate":
        add(32193, L(32194))
    add(32195, info.get("subscriptionName"))
    add(32196, L(STATES[state]) if state in STATES else state)
    if now.get("freeTrial") == "Yes" or _dict(details.get("recurlySubDetails")).get("isFreeTrial") is True:
        add(32197, L(32198))
    add(32199, _price(now.get("price")))
    add(32200 if state == "Subscribed" else 32201 if state in ENDED else 32206,
        local_date(now.get("subscriptionExpiration"), date_format))
    add(32202, local_date(details.get("resumeSubscriptionDate"), date_format))
    if kind in DIRECT:
        add(32193, "Starz")
    elif kind and kind != "Unknown":
        add(32193, info.get("purchasedThrough") or kind)
    if devices is not None:
        add(32203, L(32204) % (devices, 6))
    add(32205, info.get("linkToManageSubscription"))
    return out
