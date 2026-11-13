"""Contact enrichment: from a property's own website to the mailbox a sales enquiry may go to.

``website.find_contacts`` is the entry point; ``emails`` holds the pure extraction and ranking
rules and ``mx`` the mail-domain check. Nothing here sends mail or decides compliance.
"""

from __future__ import annotations

from staylens.enrich.emails import UNSUITABLE_SCORE, classify_email, extract_emails, score_email
from staylens.enrich.mx import has_mx
from staylens.enrich.website import WebsiteContacts, find_contacts, is_own_website

__all__ = [
    "UNSUITABLE_SCORE",
    "WebsiteContacts",
    "classify_email",
    "extract_emails",
    "find_contacts",
    "has_mx",
    "is_own_website",
    "score_email",
]
