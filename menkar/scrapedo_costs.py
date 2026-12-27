"""Scrape.do preflight ceilings, from public request-costs docs checked 2026-10-15.

https://scrape.do/documentation/request-costs/
The provider applies some profiles automatically. These prices are ceilings used to
skip unaffordable requests, never reported as actual usage (the response header is).
"""
import re

DOMAIN_CREDITS = {
    'akakce.com': 10, 'capterra.com': 10, 'hermes.com': 10, 'leboncoin.fr': 10,
    'mouser.com': 10, 'lowes.com': 10, 'cineworld.co.uk': 20, 'chewy.com': 50,
    'fastpeoplesearch.com': 25, 'g2.com': 25, 'leroymerlin.fr': 25, 'mscdirect.com': 25,
    'naver.com': 25, 'realestate.com.au': 25, 'therealreal.com': 25, 'linkedin.com': 30,
    'aircanada.com': 75, 'jd.com': 75, 'carsales.com.au': 200, 'sainsburys.co.uk': 200,
}
WILDCARD_CREDITS = {'google': 10, 'idealista': 10, 'shein': 25, 'shopee': 100, 'nordstrom': 25}


def request_ceiling(host, premium, render):
    special = max((cost for domain, cost in DOMAIN_CREDITS.items()
                   if host == domain or host.endswith('.' + domain)), default=0)
    special = max(special, max((cost for domain, cost in WILDCARD_CREDITS.items()
                               if re.search(r'(^|\.)' + domain + r'\.[a-z.]+$', host)), default=0))
    # Domains with a residential default cost 25, not 10, when render is also requested.
    residential = premium or special >= 10
    return max(special, (25 if render else 10) if residential else (5 if render else 1))
