"""In-app purchase disclosure appended to the App Store description.

Deterministic code, NOT an LLM field — the same reasoning as the Field Normalizer
and the keyword byte-fit: this text is mechanically derivable from the input, and
it is legally load-bearing, so a model paraphrasing it is pure downside.

Apple requires apps with auto-renewable subscriptions to disclose the renewal
terms and link functional Terms and Privacy URLs (App Store Review Guideline
3.1.2), and rejects metadata that advertises purchases the app does not actually
offer (Guideline 2.3.1). Both failure modes are avoided the same way: the block
is emitted only from what `monetization` declares, and it is emitted verbatim.

An app with no in-app purchases gets no block at all.
"""

from __future__ import annotations

# Charge/renewal wording follows Apple's own current terminology ("Apple Account",
# which replaced "Apple ID" account-wide in 2024). Kept as a module constant so
# the exact sentences are reviewable in one place rather than built by string
# arithmetic at call time.
_PAYMENT_LINE = "- Payment is charged to your Apple Account at confirmation of purchase"
_RENEWAL_LINE = ("- Subscriptions auto-renew unless canceled at least 24 hours before "
                 "the end of the period")
_MANAGE_LINE = "- Manage or cancel anytime in Apple Account settings"


def _join_human(items: list[str]) -> str:
    """['Weekly'] -> 'Weekly'; ['Weekly','Yearly'] -> 'Weekly and yearly';
    ['A','B','C'] -> 'A, b and c'. Only the first term keeps its capitalization,
    since the result opens a sentence fragment."""
    clean = [i.strip() for i in items if i and i.strip()]
    if not clean:
        return ""
    head, *rest = clean
    lowered = [r.lower() for r in rest]
    if not lowered:
        return head
    if len(lowered) == 1:
        return f"{head} and {lowered[0]}"
    return f"{head}, {', '.join(lowered[:-1])} and {lowered[-1]}"


def build_purchase_disclosure(monetization) -> str:
    """The disclosure block for this app's actual purchases, or "" if it sells
    nothing in-app.

    The auto-renewal sentences are included ONLY when auto-renewing subscriptions
    exist — claiming auto-renewal for an app that sells only one-time packs would
    be false in the other direction.
    """
    plans = [p for p in monetization.subscription_plans if p and p.strip()]
    one_time = [p for p in monetization.one_time_purchases if p and p.strip()]
    if not plans and not one_time:
        return ""

    if plans and one_time:
        offer = f"- {_join_human(plans)} plans, plus one-time {_join_human(one_time).lower()}"
    elif plans:
        offer = f"- {_join_human(plans)} plans"
    else:
        offer = f"- One-time {_join_human(one_time).lower()}"

    heading = "Subscription Details" if plans else "In-App Purchase Details"
    lines = [heading, offer, _PAYMENT_LINE]
    if plans:
        lines += [_RENEWAL_LINE, _MANAGE_LINE]
    if monetization.terms_url:
        lines.append(f"Terms: {monetization.terms_url}")
    if monetization.privacy_url:
        lines.append(f"Privacy: {monetization.privacy_url}")
    return "\n".join(lines)


def append_disclosure(description: str, monetization) -> str:
    """Append the disclosure to a generated description, separated by a blank
    line. Idempotent on the heading so a repair-loop retry cannot stack two
    copies into the same description."""
    block = build_purchase_disclosure(monetization)
    if not block:
        return description
    heading = block.split("\n", 1)[0]
    if heading in description:
        return description
    return f"{description.rstrip()}\n\n{block}"
