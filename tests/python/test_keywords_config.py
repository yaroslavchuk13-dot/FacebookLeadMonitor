"""Checks the real config/keywords.txt against real-life examples (fire stopping jobs in London)."""

import pytest

from lead_monitor.core.config import BASE_DIR
from lead_monitor.filters.keywords import parse_keyword_text

FILTER = parse_keyword_text((BASE_DIR / "config" / "keywords.txt").read_text(encoding="utf-8-sig"))

LEADS = [
    "CSCS Fire Stopper required tomorrow in Greenwich\n£27.50 per hour\nMust own own tools & cscs\n"
    "If you can start please call Keano 07545 209 197",
    "Apex Resources LTD is looking for a fire stopper in MOORGATE\n9hrs paid\nContract rate £25/h\n"
    "CSCS card is needed, PPE, TOOLS\nIf available call Jake on +44 7345 405556",
    "Need a fire stopper in Croydon, £200 a day, start Monday",
    "We're hiring passive fire operatives for a site in SE10, immediate start",
    "2 x firestoppers wanted, Canary Wharf, CIS £220/day",
    # real post from the server (01.12.2026)
    "JOIN OUR FIRE STOPPING TEAM – WORK AVAILABLE NOW!\nWe are currently seeking an experienced "
    "Fire Stopping Operative for an upcoming project in London. We need someone reliable",
    # price work without a price
    "Fire stoppers, pricework, Stratford E15, start Monday",
    # vacancies that the old, too wide [exclude] words rejected
    "Fire stoppers needed in Canary Wharf, £220 a day. If anyone needs more info DM me",
    "We are looking for fire stoppers for work in London, start Monday",
    "Looking for work? We need 2 fire stoppers in Croydon, £25 per hour",
    "Anyone needing a job? Fire stopper required in SE1, immediate start",
    "Fire stopper wanted in Stratford, company selling point: weekly pay, £200 a day",
    # Facebook lost the line breaks: "requiredMust", "LondonMust"
    "Firestopper and/or Fixer requiredMust have experience with fire board installationLondon SE1",
    # projects for a period (wanted), also "temp to perm"
    "Fire stoppers needed for a 3 month project in Canary Wharf, £200 a day",
    "Fire stoppers needed in SE1, long term project, 6 months+, £220 a day",
    "Fire stopper required in Croydon, temp to perm, £25 per hour",
    "Fire stopper required in Croydon, temp-to-permanent, £25 per hour",
    "Fire stopper needed in London, £1,200 per week",
]

NOT_LEADS = [
    # outside London
    "Linsco Recruitment\nFire Door Installers required on site in Watford, WD24\n"
    "Blue CSCS Card, DBS and Asbestos required\nAt least 1 months\n£250 per day",
    "4x Fire Door Carpenters\nPO21-Portsmouth\nBlue CSCS\ndbs enhanced\nrate negotiable doe\nStart asap",
    # workers looking for a job
    "Team of 3 Firestoppers Looking for Work ASAP\nCIS / Contract – Open to discuss\n"
    "We are based in Coventry and travel together in one car",
    "Fire stopper looking for work in London, own tools and CSCS",
    "Anyone need a fire stopper in London? Available from Monday",
    "Does anyone need 2 experienced firestoppers? We are in London, £200 a day",
    "Looking for some work in London, fire stopper with own tools, start asap",
    "Fire door fitter looking for a job in London, can start tomorrow",
    "Any fire stopping work available in the midlands or surrounding areas 2 blue cscs fire stoppers",
    # office job, not on site (real post, 01.12.2026)
    "WE'RE HIRING – PASSIVE FIRE PROTECTION\nQuantity Surveyor / Commercial Project Manager Essex / London",
    # permanent jobs: only projects for a period are wanted
    "Permanent Fire Stopper position in London, company van, start asap",
    "We're hiring a fire stopping supervisor, perm role, London SE1",
    "Fire stopper required in London, £38,000 per annum",
    "Fire door installer needed in Croydon, salary £32k + van",
    "Fire stopper wanted, London, £35,000 + benefits package",
    # not a job post
    "Let's welcome our new members to the group! Sean, Ihor, Julius",
    "DBS FIRE IS POORLY TODAY! One of them days where the body says NO",
    "Get your CSCS card fast — CSCS course in London, get registered today, £150",
    # company advertising its services (real post, 24.11.2026)
    "You NEED this know this before your next periodic Fire Risk Assessment\n- 02033 931661\n"
    "Fire risk assessment London: escape routes, fire doors, alarm, emergency lighting",
    "Fire door installation and fire stopping services in London. We offer free quote, call us today",
]


@pytest.mark.parametrize("text", LEADS)
def test_job_offers_in_london_are_leads(text: str) -> None:
    result = FILTER.match(text)
    assert result.is_lead, f"missing groups: {result.missing_groups}, excluded by: {result.excluded_by}"


@pytest.mark.parametrize("text", NOT_LEADS)
def test_other_posts_are_not_leads(text: str) -> None:
    assert not FILTER.match(text).is_lead
