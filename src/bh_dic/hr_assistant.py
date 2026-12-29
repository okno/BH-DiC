"""Deterministic request context and local Senior-HR presentation helpers.

The provider remains an intent router.  Relative dates and presentation are
resolved locally so no DIC result or employee identity has to be sent back to a
model provider.
"""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from bh_dic.language import BotLanguageProfile
from bh_dic.openai.schemas import ActionClass, IntentEnvelope, Sensitivity
from bh_dic.security.sanitization import InputValidationError, validate_employee_id

_AGGREGATE_MARKERS = ("quanti", "conteggio", "numero", "totale", "organico")
_AGGREGATE_PATTERN = re.compile(
    rf"\b(?:{'|'.join(re.escape(marker) for marker in _AGGREGATE_MARKERS)})\b",
    re.IGNORECASE,
)
_NEXT_MONTH = re.compile(
    r"\b(?:nel\s+)?(?:prossimo\s+mese|mese\s+prossimo)\b",
    re.IGNORECASE,
)
_THIS_MONTH = re.compile(
    r"\b(?:in\s+)?questo\s+mese\b",
    re.IGNORECASE,
)
_NEGATED_REQUEST = re.compile(r"\b(?:no|non|senza)\b", re.IGNORECASE)
_NEXT_DAYS = re.compile(
    r"\b(?:prossim[ioe]?\s+|nei\s+prossim[ei]\s+|entro(?:\s+i)?\s+)(\d{1,3})\s+giorn[io]\b",
    re.IGNORECASE,
)
_NEXT_MONTHS = re.compile(
    r"\bprossim[ei]\s+(uno|due|tre|quattro|cinque|sei|sette|otto|nove|dieci|undici|"
    r"dodici|\d{1,2})\s+mes[ei]\b",
    re.IGNORECASE,
)
_MONTH_COUNT = {
    "uno": 1,
    "due": 2,
    "tre": 3,
    "quattro": 4,
    "cinque": 5,
    "sei": 6,
    "sette": 7,
    "otto": 8,
    "nove": 9,
    "dieci": 10,
    "undici": 11,
    "dodici": 12,
}
_PAGE_NUMBER_BY_WORD = {
    "prima": 1,
    "seconda": 2,
    "terza": 3,
    "quarta": 4,
    "quinta": 5,
    "sesta": 6,
    "settima": 7,
    "ottava": 8,
    "nona": 9,
    "decima": 10,
}
_EXPLICIT_EMPLOYEE_ID = re.compile(
    r"(?i)\b(?:employee\s*id|dipendente\s+id|id\s+dipendente|id)\s*[:#]?\s*"
    r"(?!(?:dei|del|della|delle|di|dipendente|dipendenti)\b)"
    r"([A-Za-z0-9_-]{1,64})\b"
)
_NUMERIC_EMPLOYEE_TARGET = re.compile(r"(?i)\bdipend(?:ente|e|ete)\s+([0-9]{1,19})\b")
_ROUTER_EMPLOYEE_PLACEHOLDER = "EMP-LOCAL-REDACTED"
_LOCAL_SEARCH = re.compile(
    r"(?is)\b(?:cerca|trova|trovami|search)\s+"
    r"(?:il\s+dipendente\s+|la\s+dipendente\s+|dipendente\s+|employee\s+)?(.+)$"
)
_DIRECT_EMPLOYEE_SEARCH = re.compile(
    r"(?is)^\s*(?:cerca|trova|trovami|search)\s+"
    r"(?:(?:il|la|un|una)\s+)?(?:dipendente|employee)\s+(.+?)[?!.]*\s*$"
)
_BARE_EMPLOYEE_SEARCH = re.compile(
    r"(?is)^\s*(?:cerca|trova|trovami|search)\s+"
    r"([\wÀ-ÿ'-]{2,64}(?:\s+[\wÀ-ÿ'-]{2,64}){0,3})[?!.]*\s*$"
)
_EMPLOYEE_EXISTENCE_SEARCH = re.compile(
    r"(?is)^\s*(?:c(?:[\x27\u2019]\s*[èe]|e)|esiste)\s+(?:un(?:a|o)?\s+)?"
    r"(?:dipend(?:ente|e|ete)|employee)\s+"
    r"(?:(?:che\s+)?(?:si\s+chiama|chiamat[oa])|di\s+nome)\s+(.+?)[?!.]*\s*$"
)
_EMPLOYEE_EXISTENCE_CHECK = re.compile(
    r"(?is)^\s*(?:verifica|controlla|cerca)\s+(?:se\s+)?(?:l[\x27\u2019]\s*)?"
    r"esistenza\s+(?:di\s+)?(?:un(?:a|o)?\s+)?"
    r"(?:dipend(?:ente|e|ete)|employee)\s+(.+?)[?!.]*\s*$"
)
_EMPLOYEE_STATUS_LIST_FOLLOWUP = re.compile(
    r"(?i)^\s*(?:dimmi|mostrami|elencami|fammi\s+vedere)\s+(?:quelli|quelle)\s+"
    r"(?:che\s+sono\s+)?(?:attiv[ei]|inattiv[ei]|disattivat[ei]|cessat[ei])\s*[?!.]*\s*$"
)
_EMPLOYEE_TERM = re.compile(
    r"\b(?:dipend(?:ent\w*|e|ete)|employee\w*|organico|collaborator\w*|personale|staff|"
    r"lavorator\w*)\b",
    re.IGNORECASE,
)
_LIST_MARKER = re.compile(
    r"\b(?:dimmi|elenc\w*|lista|mostra\w*|stampa\w*|tabella|visualizza\w*|"
    r"fammi\s+vedere)\b",
    re.IGNORECASE,
)
_STATUS_ONLY_COUNT = re.compile(
    r"(?i)^\s*(?:quanti|quante|numero|totale|conteggio)\s+"
    r"(?:(?:dipendenti|persone|collaboratori)\s+)?(?:sono|risultano)?\s*"
    r"(?:attiv[ei]|inattiv[ei]|disattivat[ei]|cessat[ei])\s*[?!.]*\s*$"
)
_EMPLOYEE_SORT_REQUEST = re.compile(
    r"(?i)^\s*(?:ordina|riordina|metti\s+in\s+ordine)\s+"
    r"(?:(?:i|le|gli)\s+)?(?:dipendenti|employee|organico)?\s*"
    r"(?:per|in\s+base\s+a)\s+"
    r"(?P<field>nome|cognome|matricola|stato|contratto|scadenza)\b"
    r"(?P<tail>.*)$"
)
_EMPLOYEE_GROUP_FILTER = re.compile(
    r"(?i)^\s*(?:filtra|mostra|mostrami|elenca|elencami|fammi\s+vedere|dimmi)\s+"
    r"(?:(?:i|le|gli)\s+)?(?:dipendenti|employee|collaboratori|personale)\b"
    r".*?\b(?:reparto|gruppo|team)\s+(?P<group>[\wÀ-ÿ'-]{2,64})\b"
)
_EMPLOYEE_PAGE_REQUEST = re.compile(
    r"(?i)\b(?:(?P<leading>prima|seconda|terza|quarta|quinta|sesta|settima|ottava|nona|"
    r"decima|[1-9][0-9]{0,3})\s+pagina|(?:pagina|pag\.)\s*(?:numero\s+)?"
    r"(?P<trailing>prima|seconda|terza|quarta|quinta|sesta|settima|ottava|nona|decima|"
    r"[1-9][0-9]{0,3}))\b"
)
_CAPABILITIES_MARKER = re.compile(
    r"\b(?:funzioni|funzionalit[aà]|capabilit(?:y|ies)|cosa\s+(?:puoi|sa)\s+fare)\b",
    re.IGNORECASE,
)
_EXPORT_FORMAT = re.compile(
    r"\b(?P<format>xlsx|excel|foglio\s+di\s+calcolo|pdf|docx|doc|word|documento)\b",
    re.IGNORECASE,
)
_PAYROLL_TERM = re.compile(
    r"\b(?:bust[ae](?:\s+pag[ae])?|cedolin[oi]|payroll\w*)\b",
    re.IGNORECASE,
)
_PAYROLL_COLLECTIVE = re.compile(
    r"\b(?:quali|chi|elenc\w*|lista|tutti\s+i\s+dipendenti|dipendenti)\b",
    re.IGNORECASE,
)
_PAYROLL_MONTH = re.compile(
    r"\b(gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|"
    r"ottobre|novembre|dicembre)\b",
    re.IGNORECASE,
)
_PAYROLL_YEAR = re.compile(r"\b(20\d{2})\b")
_NET_PAY_REQUEST = re.compile(
    r"\b(?:stipendi\w*|retribuzion\w*)(?:\s+nett\w*)?\s+(?:di|del|della|per)\b|"
    r"^\s*stipendi\w*(?:\s+nett\w*)?\s+"
    r"(?!(?:medi[oa]|mensil[ei]|annual[ei]|lord[oaie]|total[ei])\b)|"
    r"\bpaga\s+nett\w*\s+(?:di|del|della|per)\b|"
    r"\bnett\w*\s+(?:mensile|da\s+pagare|di\b|del\b|della\b|per\b)|"
    r"\bultim[oa]\s+(?:mese\s+pagat[oa]|busta\s+paga|cedolino)\b",
    re.IGNORECASE,
)
_COLLOQUIAL_PAY_REQUEST = re.compile(
    r"\bquanto\s+(?:(?:ha|aveva)\s+(?:preso|percepito|ricevuto|guadagnato|incassato)|"
    r"(?:e|è)\s+stat[oa]\s+pagat[oa]|(?:hanno|abbiamo)\s+pagato|"
    r"(?:prende|percepisce|riceve|guadagna|incassa))\b",
    re.IGNORECASE,
)
_DIRECT_STIPEND_PAY_REQUEST = re.compile(
    r"(?i)\b(?:che|qual(?:e|\s+è)|quanto)\s+(?:stipendi?\w*|"
    r"retribuzion\w*|pag[ae]|nett\w*)\b|"
    r"\bqual\s+è\s+(?:il|lo|la|un|una)\s+(?:stipendi?\w*|"
    r"retribuzion\w*|pag[ae]|nett\w*)\b"
)
_DIRECT_PAY_LOOKUP_REQUEST = re.compile(
    r"(?i)\b(?:controlla|mostra|visualizza|verifica|recupera|dimmi|"
    r"fammi\s+vedere)\s+(?:la\s+)?(?:paga|stipendi?\w*|"
    r"retribuzion\w*|nett\w*)\b"
)
_PAYROLL_COMPARISON = re.compile(
    r"(?ix)\b(?:"
    r"(?:chi|qual(?:e)?|quanto)\b.{0,56}\b(?:guadagn\w*|pres[oa]|prend\w*|percep\w*|"
    r"ricev\w*|incass\w*|pagat\w*|stipendi\w*|retribuzion\w*|nett\w*)"
    r".{0,40}\b(?:pi[uù]|meno|maggior\w*|minor\w*|massim\w*|minim\w*|alt\w*|bass\w*)|"
    r"(?:stipendi\w*|retribuzion\w*|nett\w*|bust[ae]\s+pag[ae]|cedolin\w*)"
    r".{0,64}\b(?:pi[uù]\s+alt\w*|pi[uù]\s+bass\w*|maggior\w*|minor\w*|"
    r"massim\w*|minim\w*|classifica|ranking|top|media|confront\w*|compar\w*)|"
    r"(?:classifica|ranking|top|confront\w*|compar\w*|media)"
    r".{0,64}\b(?:stipendi\w*|retribuzion\w*|nett\w*|bust[ae]\s+pag[ae]|cedolin\w*)"
    r")\b"
)
_PAYROLL_COMPARISON_MINIMUM = re.compile(r"(?i)\b(?:meno|pi[uù]\s+bass\w*|minor\w*|minim\w*)\b")
_PAYROLL_COMPARISON_AVERAGE = re.compile(r"(?i)\b(?:media|medio|media\s+netta)\b")
_PAYROLL_COMPARISON_RANKING = re.compile(r"(?i)\b(?:classifica|ranking|top|graduatoria|ordin\w*)\b")
_PAYROLL_COMPARISON_LIMIT = re.compile(
    r"(?ix)\b(?:top\s*)?(?P<limit>[2-9]|1\d|2[0-5])\s+"
    r"(?:stipendi\w*|retribuzion\w*|nett\w*|bust[ae]\s+pag[ae]|cedolin\w*)\b"
)
_COLLOQUIAL_PAY_TARGET = re.compile(
    r"(?is)\bquanto\s+(?:(?:ha|aveva)\s+(?:preso|percepito|ricevuto|guadagnato|"
    r"incassato)|(?:e|è)\s+stat[oa]\s+pagat[oa]|(?:hanno|abbiamo)\s+pagato|"
    r"(?:prende|percepisce|riceve|guadagna|incassa))\s+"
    r"(?:(?:di\s+)?nett[oa]\s+)?"
    r"(?:il\s+dipendente\s+|la\s+dipendente\s+|il\s+|la\s+)?(.+?)"
    r"(?=\s+(?:(?:a|di|nel|per)\s+(?:(?:mese\s+)?(?:di\s+)?)?)?"
    r"(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|"
    r"agosto|settembre|ottobre|novembre|dicembre)\b|\s+(?:nel|del)\s+20\d{2}\b|[?!.]|$)"
)
_SUBJECT_FIRST_COLLOQUIAL_PAY_TARGET = re.compile(
    r"(?is)^\s*(.+?)\s+quanto\s+(?:(?:ha|aveva)\s+"
    r"(?:preso|percepito|ricevuto|guadagnato|incassato)|(?:prende|percepisce|riceve|"
    r"guadagna|incassa))\s+(?:(?:di\s+)?nett[oa]\s+)?"
    r"(?=a\s+(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|"
    r"ottobre|novembre|dicembre)\b|nel\s+mese\s+di\s+|nel\s+20\d{2}\b|[?!.]|$)"
    r"(?:.*?)(?=\s+(?:a|di|nel|per)\s+(?:mese\s+)?(?:di\s+)?(?:gennaio|febbraio|"
    r"marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\b|"
    r"\s+(?:nel|del)\s+20\d{2}\b|[?!.]|$)"
)
_DIRECT_STIPEND_PAY_TARGET = re.compile(
    r"(?is)\b(?:che|qual(?:e|\s+è)|quanto)\s+(?:stipendi?\w*|"
    r"retribuzion\w*|pag[ae]|nett\w*)\s+"
    r"(?:(?:il|lo|la|un|una)\s+)?"
    r"(?:(?:nett\w*|mensil\w*)\s+)?"
    r"(?:ha|prende|percepisce|riceve|guadagna|incassa|corrisponde)\s+"
    r"(?:il\s+dipendente\s+|la\s+dipendente\s+|il\s+|la\s+)?(.+?)"
    r"(?=\s+(?:(?:a|di|nel|per)\s+(?:(?:mese\s+)?(?:di\s+)?)?)?"
    r"(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|"
    r"novembre|dicembre)\b|\s+(?:nel|del)\s+20\d{2}\b|[?!.]|$)"
)
_NET_PAY_TARGET = re.compile(
    r"(?is)\b(?:(?:stipendi\w*|retribuzion\w*)(?:\s+nett\w*)?|"
    r"paga(?:\s+nett\w*)?|nett\w*)\s+"
    r"(?:(?:di|del|della|per)\s+)?(?:il\s+dipendente\s+|la\s+dipendente\s+)?"
    r"(.+?)(?=\s+(?:del\s+)?mese\b|\s+(?:a|di|per)\s+(?:gennaio|febbraio|marzo|aprile|"
    r"maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\b|[?!.]|$)"
)
_LATEST_PAY_TARGET = re.compile(
    r"(?is)\b(?:ultim[oa]\s+(?:mese\s+pagat[oa]|busta\s+paga|cedolino)|"
    r"nett\w*\s+(?:dell['\u2019]?|del\s+)?ultim[oa]\s+mese(?:\s+pagat[oa])?)\s+"
    r"(?:di|del|della|per)\s+(?:il\s+dipendente\s+|la\s+dipendente\s+)?"
    r"(.+?)(?=[?!.]|$)"
)
_PROFILE_TERM = re.compile(
    r"\b(?:profilo|anagrafica|dossier(?:\s+hr)?|tutti\s+i\s+dati|dati\s+disponibili|"
    r"(?:i\s+suoi|le\s+sue)\s+(?:dati|informazioni)|la\s+sua\s+scheda|"
    r"dati\s+anagrafic\w*|tutti\s+i\s+record|record\s+(?:del(?:la)?|di)\s+dipend\w*|"
    r"dati\s+(?:del(?:la)?|di)\s+dipend\w*|scheda\s+(?:del(?:la)?|di)\s+dipend\w*|"
    r"tutto\s+su|"
    r"tutte\s+le\s+informazioni(?:\s+disponibili)?|tutto\s+quello\s+che\s+sai)\b",
    re.IGNORECASE,
)
_LOCAL_RESOURCE_TERMS: tuple[tuple[re.Pattern[str], str, Sensitivity], ...] = (
    (re.compile(r"\b(?:document[oi]|documents?)\b", re.I), "EMP-DOC-001", Sensitivity.HIGH),
    (
        re.compile(r"\b(?:ruol[oi]|roles?|permess[oi]|grupp[oi])\b", re.I),
        "EMP-RBAC-001",
        Sensitivity.HIGH,
    ),
    (
        re.compile(
            r"\b(?:timbratur\w*|timbr(?:a|are|ano)|timestamps?|access[oi]\s+presenze)\b",
            re.I,
        ),
        "EMP-TIME-001",
        Sensitivity.HIGH,
    ),
    (
        re.compile(
            r"\b(?:bilanc(?:io|i)|sald[oi]|contator[ei]|balances?)\b|"
            r"\b(?:ferie|permess\w*)\b(?=.{0,64}\b(?:rest\w*|residu\w*|"
            r"maturat\w*|disponibil\w*))",
            re.I,
        ),
        "EMP-BAL-001",
        Sensitivity.HIGH,
    ),
    (
        re.compile(r"\b(?:maturazion[ei]|maturations?|rate[oi]|maturat\w*)\b", re.I),
        "EMP-MAT-001",
        Sensitivity.HIGH,
    ),
    (
        re.compile(r"\b(?:contratt[oi]|contracts?)\b", re.I),
        "EMP-CONTRACT-001",
        Sensitivity.HIGH,
    ),
)
_NAMED_EMPLOYEE_TARGET = re.compile(
    r"(?is)\b(?:del(?:la)?\s+dipendente|dipendente)\s+"
    r"(.+?)(?=\s+(?:del|nel|per|a)\s+(?:mese|periodo|20\d{2})\b|[?!.]|$)"
)
_RESOURCE_OF_TARGET = re.compile(
    r"(?is)\b(?:document[oi]|ruol[oi]|permess[oi]|timbratur\w*|bilanc(?:io|i)|sald[oi]|"
    r"contator[ei]|maturazion[ei]|contratt[oi])\s+(?:di|del|della)\s+"
    r"(?:il\s+dipendente\s+|la\s+dipendente\s+|dipendente\s+)?"
    r"(.+?)(?=\s+(?:del|nel|per|a)\s+(?:mese|periodo|20\d{2})\b|[?!.]|$)"
)
_PROFILE_TARGET = re.compile(
    r"(?is)\b(?:profilo|anagrafica|dossier(?:\s+hr)?|tutti\s+i\s+dati|"
    r"tutti\s+i\s+record|dati\s+disponibili|dati\s+anagrafic\w*|"
    r"dati|record|informazioni|dettagli|scheda|"
    r"tutte\s+le\s+informazioni(?:\s+disponibili)?|"
    r"tutto(?:\s+quello\s+che\s+sai)?)(?:\s+complet[oa])?\s+"
    r"(?:di|del|della|su|per)\s+"
    r"(?:(?:il|la)\s+)?(?:dipend(?:ente|e|ete)\s+|employee\s+)?"
    r"(.+?)(?=[?!.]|$)"
)
_CONVERSATIONAL_PROFILE_TARGET = re.compile(
    r"(?is)^\s*(?:chi\s+(?:e|è)|parlami\s+(?:di|del|della)|"
    r"cosa\s+sai\s+(?:di|su)|dimmi\s+qualcosa\s+(?:di|su)|"
    r"qual(?:e|i)?\s+è\s+la\s+situazione\s+(?:di|del|della))\s+"
    r"(?:(?:il|la)\s+)?(?:dipend(?:ente|e|ete)\s+|employee\s+)?"
    r"(.+?)[?!.]*\s*$"
)
_RESOURCE_FOR_TARGET = re.compile(
    r"(?is)\b(?:document[oi](?:\s+in\s+scadenza)?|ferie|permess\w*|"
    r"bilanc(?:io|i)|sald[oi]|contator[ei]|maturazion[ei]|rate[oi]|maturat\w*|"
    r"contratt[oi])\b"
    r".{0,48}?\b(?:per|da)\s+(?:il\s+dipendente\s+|la\s+dipendente\s+|"
    r"dipendente\s+)?(.+?)(?=[?!.]|$)"
)
_DOCUMENT_CONTEXT_TARGET = re.compile(
    r"(?is)(?:\bdocument[oi]\s+(?:di|del|della)\s+(.+?)\s+"
    r"(?:sono|risultano|che\s+sono)\s+(?:in\s+scadenza|scadut[oi]|da\s+firmare|"
    r"da\s+leggere)(?=[?!.]|$)|\bdocument[oi]\s+(?:in\s+scadenza|scadut[oi]|"
    r"da\s+firmare|da\s+leggere)\s+(?:per|di|del|della)\s+(.+?)(?=[?!.]|$))"
)
_LEAVE_BALANCE_TARGET = re.compile(
    r"(?is)\b(?:quant[ei]\s+)?(?:ferie|permess\w*)\b.{0,64}?"
    r"\b(?:rest\w*|residu\w*|maturat\w*|disponibil\w*)\b.{0,24}?"
    r"\b(?:a|di|per|da)\s+(.+?)(?=[?!.]|$)"
)
_LEAVE_BALANCE_SUBJECT_TARGET = re.compile(
    r"(?is)\b(?:ferie|quant[ei]\s+giorni\s+(?:di\s+)?permess\w*)\s+"
    r"(?:ha|hanno|restano|rimangono)\s+(.+?)(?=[?!.]|$)"
)
_LEAVE_BALANCE_SUMMARY_TARGET = re.compile(
    r"(?is)\b(?:sald[oi]|bilanc(?:io|i))(?:\s+20\d{2})?\b.{0,48}?"
    r"\b(?:ferie|permess\w*)?\b.{0,24}?\b(?:di|per|da)\s+(.+?)(?=[?!.]|$)"
)
_ROLE_SUBJECT_TARGET = re.compile(
    r"(?is)(?:\b(?:permess[oi]|ruol[oi])\b.{0,24}?\bha\s+(.+?)"
    r"(?:\s+(?:sul|nel)\s+portale\b|(?=[?!.]|$))|"
    r"\b(?:a\s+qual[ei]\s+)?grupp[oi]\s+appartiene\s+(.+?)(?=[?!.]|$))"
)
_TIME_SUBJECT_TARGET = re.compile(
    r"(?is)^\s*(?:il\s+dipendente\s+|la\s+dipendente\s+|dipendente\s+)?"
    r"(.+?)\s+(?:pu[oò]\s+timbr(?:a|are)|(?:è|e)\s+abilitat[oa]\s+all[ae]\s+"
    r"timbratur\w*)\b"
)
_CLOCK_REQUEST = re.compile(
    r"(?i)^\s*(?:(?:scusa|per\s+favore)[,;:]?\s+)?"
    r"(?:che\s+ore\s+sono|che\s+ora\s+(?:è|e)|"
    r"qual(?:\s+è|\s+e)\s+l['\u2019]?ora|"
    r"mi\s+(?:dici|dice)\s+l['\u2019]?ora)\s*[?!.]*\s*$"
)
_CONTRACT_SUBJECT_TARGET = re.compile(
    r"(?is)\b(?:che|qual[ei]?)\s+contratt[oi]\s+(?:ha|hanno)\s+(.+?)(?=[?!.]|$)"
)
_MATURATION_SUBJECT_TARGET = re.compile(
    r"(?is)(?:\bcosa\s+ha\s+maturat[oa]\s+(.+?)(?=[?!.]|$)|"
    r"\brate[oi]\s+maturat[ei]\s+(?:di|da|per)\s+(.+?)(?=[?!.]|$))"
)
_PAYROLL_DOCUMENT_TARGET = re.compile(
    r"(?is)\b(?:bust[ae](?:\s+pag[ae])?|cedolin[oi]|pag[ae]|stipendi?\w*|"
    r"retribuzion\w*)\s+"
    r"(?:(?:pi[uù]\s+recente|pi[uù]\s+nuov[oa]|ultim[oa])\s+)?"
    r"(?:(?:di|del|della|per)\s+)?"
    r"(?:il\s+dipendente\s+|la\s+dipendente\s+|dipendente\s+)?"
    r"(.+?)(?=\s+(?:(?:a|di|nel|per)\s+(?:(?:mese\s+)?(?:di\s+)?)?)?"
    r"(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|"
    r"novembre|dicembre)\b|\s+(?:nel|del)\s+20\d{2}\b|[?!.]|$)"
)
_BARE_RESOURCE_TARGET = re.compile(
    r"(?is)^\s*(?:document\w*|ruol\w*|permess\w*|contratt\w*|"
    r"timbratur\w*|maturazion\w*|rate[oi])\s+"
    r"(?:(?:di|del|della|per|a)\s+)?(.+?)[?!.]*\s*$"
)
_GENERIC_TARGET_WORDS = frozenset(
    {
        "indicato",
        "indicata",
        "questa persona",
        "questa dipendente",
        "questo dipendente",
        "selezionato",
        "selezionata",
    }
)
_RESOURCE_READ_ACTION = re.compile(
    r"\b(?:dimmi|mostra\w*|controlla\w*|vedere|recupera\w*|confronta\w*|qual[ei]?|quali|"
    r"chi|che|cosa|apri\w*|verifica\w*|riporta\w*|dammi|cerca\w*|esporta\w*|"
    r"trova\w*|fammi\s+vedere)\b",
    re.IGNORECASE,
)
_CASUAL_CHAT_REQUEST = re.compile(
    r"(?i)^\s*(?:(?:ehi|hey|ciao|salve|buongiorno|buonasera|buonanotte|grazie|"
    r"grazie mille|ok|okay|perfetto|va bene|come stai|come va|tutto bene)[,;:.!?]*"
    r"(?:\s+(?:bot|assistente|team|a tutti))?)\s*$"
)
_MONTH_NUMBER_BY_NAME = {
    "gennaio": 1,
    "febbraio": 2,
    "marzo": 3,
    "aprile": 4,
    "maggio": 5,
    "giugno": 6,
    "luglio": 7,
    "agosto": 8,
    "settembre": 9,
    "ottobre": 10,
    "novembre": 11,
    "dicembre": 12,
}
_EXPORT_ACTION = re.compile(
    r"\b(?:genera\w*|crea\w*|prepara\w*|esporta\w*|scarica\w*|fammi|produci)\b",
    re.IGNORECASE,
)
_ACTIVATE_ACTION = re.compile(
    r"\b(?:attiva|ativa|riattiva|riativa|ri-?attiva)\b",
    re.IGNORECASE,
)
_DEACTIVATE_ACTION = re.compile(
    r"\b(?:disattiva|disativa|disattivia|disattivia|rendi\s+inattiv[oa])\b",
    re.IGNORECASE,
)
_STATUS_TARGET = re.compile(
    r"(?is)\b(?:attiva|ativa|riattiva|riativa|ri-?attiva|disattiva|disativa|disattivia|"
    r"rendi\s+inattiv[oa])\b\s+(?:il\s+|la\s+|un\s+|una\s+)?"
    r"(?:dipend(?:ent\w*|e|ete)\s+)?(.+?)\s*$"
)
_MOTIVATION = re.compile(r"(?is)\b(?:motivo|motivazione)\s*[:=-]\s*(.{3,500})$")
_GENERAL_HR_TOPIC = re.compile(
    r"\b(?:hr|risorse\s+umane|ferie|permess\w*|assen\w*|malattia|maternit[aà]|paternit[aà]|"
    r"contratt\w*|ccnl|busta\s+paga|paga|cedolin\w*|stipendi\w*|retribuz\w*|"
    r"dipend(?:ent\w*|e|ete)|employee\w*|collaborator\w*|personale|staff|lavorator\w*|"
    r"timbratur\w*|presenz\w*|maturazion\w*|colloqui\w*|feedback|onboarding|offboarding|"
    r"smart\s+working)\b",
    re.IGNORECASE,
)
_OPERATIONAL_HR_ACTION = re.compile(
    r"\b(?:dimmi|quanti|conteggio|numero|totale|elenc\w*|lista|mostra\w*|stampa\w*|"
    r"tabella|visualizza\w*|cerca|trova|scad\w*|genera\w*|crea\w*|esporta\w*|"
    r"attiva|ativa|riattiva|riativa|disattiva|disativa|disattivia)\b",
    re.IGNORECASE,
)
_OPERATIONAL_HR_OBJECT = re.compile(
    r"\b(?:dipend(?:ent\w*|e|ete)|employee\w*|collaborator\w*|personale|staff|"
    r"lavorator\w*|organico|contratt\w*|document\w*|bust[ae]\s+paga|cedolin\w*|"
    r"stipendi\w*|payroll\w*|ferie|permess\w*|maturazion\w*|timbratur\w*|"
    r"presenz\w*|ruol\w*)\b",
    re.IGNORECASE,
)
_TECHNICAL_TARGET = re.compile(
    r"(?i)(?:https?://|www\.|\b(?:token|password|cookie|select|drop|curl|powershell|bash)\b)"
)
_NOTIFICATION_TERM = re.compile(
    r"\b(?:notifica|notifiche|avvis[oi]|alert)\b",
    re.IGNORECASE,
)
_NOTIFICATION_STATE = re.compile(
    r"(?i)\bsegna\w*\s+(?:la\s+)?notifica\s+(?:#\s*)?([1-9][0-9]{0,15})\s+"
    r"come\s+(non\s+)?lett[ao]\b"
)
_ROUTER_TOKEN = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9_/-]+")
_ISO_DATE_TOKEN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ROUTER_FILLER = frozenset(
    """
    a che chi ci con da dati dei del della delle di gli ha hanno hr i il in le mi nel non ogni
    per quale quali sono su tutti tutto un una uno
    """.split()
)
_CANONICAL_TERM_GROUPS: dict[str, frozenset[str]] = {
    "request": frozenset(
        "dimmi mostra visualizza voglio sapere puoi potresti verifica controlla evidenzia analizza "
        "analisi read show tell".split()
    ),
    "employee_records": frozenset(
        "dipendente dipendenti employee employees team elenco lista job gruppo".split()
    ),
    "employee_headcount": frozenset("quanti conteggio numero totale organico count total".split()),
    "employee_search": frozenset("cerca trova trovami search".split()),
    "employee_filter": frozenset("filter filtro".split()),
    "employee_sort": frozenset("sort ordina".split()),
    "employment_contract": frozenset("contract contracts contratto contratti".split()),
    "contract_deadline": frozenset("expiry expiring fine scade scadenza scadenze validità".split()),
    "next_period": frozenset("next prossimo prossimi".split()),
    "current_period": frozenset("current questo this".split()),
    "calendar_month": frozenset(
        "month mese gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre "
        "novembre dicembre".split()
    ),
    "calendar_days": frozenset("days giorno giorni".split()),
    "calendar_year": frozenset("anno year calendario".split()),
    "active_records": frozenset("active attivi attivo riattiva".split()),
    "inactive_records": frozenset("inactive disattiva disattivati disattivo chiudi".split()),
    "documents": frozenset("document documenti documento documents".split()),
    "upload_document": frozenset("upload carica".split()),
    "download_document": frozenset("download scarica".split()),
    "balances": frozenset("balance balances bilancio bilanci ferie saldo saldi contatori".split()),
    "maturations": frozenset("maturazione maturazioni ratei".split()),
    "payroll": frozenset(
        "paga paghe payroll payrolls busta buste cedolino cedolini stipendio stipendi "
        "retribuzione retribuzioni netto netti guadagna guadagnano".split()
    ),
    "payroll_comparison": frozenset(
        "confronta confronto compara comparazione classifica ranking graduatoria top".split()
    ),
    "maximum_value": frozenset("massimo massima maggiore maggior più alto alta".split()),
    "minimum_value": frozenset("minimo minima minore meno basso bassa".split()),
    "average_value": frozenset("media medio average".split()),
    "latest_record": frozenset("ultimo ultima recenti recente".split()),
    "time_access": frozenset("time timbratura timbrature presenze timestamp timestamps".split()),
    "access_roles": frozenset("accesso permessi role roles ruolo".split()),
    "notifications": frozenset("notifica notifiche notification notifications".split()),
    "employee_summary": frozenset("profilo anagrafica riepilogo informazioni".split()),
    "employee_page": frozenset("pagina pagine page".split()),
    "account_connection": frozenset("account collega disconnect".split()),
    "invitation": frozenset("invita".split()),
    "create_action": frozenset("crea".split()),
    "update_action": frozenset("correggi modifica write".split()),
    "delete_action": frozenset("elimina".split()),
    "approve_action": frozenset("approva".split()),
    "reject_action": frozenset("reject respingi".split()),
    "export_action": frozenset("esporta".split()),
    "pending_actions": frozenset("pending".split()),
    "system_status": frozenset("help status stato".split()),
    "all_records": frozenset("all".split()),
}


def _canonical_router_terms() -> dict[str, str]:
    result: dict[str, str] = {}
    for canonical, terms in _CANONICAL_TERM_GROUPS.items():
        for term in terms:
            if term in result:
                raise RuntimeError("duplicate canonical HR routing term")
            result[term] = canonical
    return result


_ROUTER_CANONICAL_TERMS = _canonical_router_terms()
_ROUTER_PROJECTED_TOKENS = frozenset(_CANONICAL_TERM_GROUPS) | {
    "[TERM_REDACTED]",
    "[LOCAL_SEARCH_REDACTED]",
    _ROUTER_EMPLOYEE_PLACEHOLDER,
}
_CONTRACT_EXPIRY_REQUIRED_TERMS = frozenset({"employment_contract", "contract_deadline"})
_CONTRACT_EXPIRY_ALLOWED_TERMS = frozenset(
    {
        "request",
        "employee_records",
        "employment_contract",
        "contract_deadline",
        "next_period",
        "current_period",
        "calendar_month",
    }
)


class HrRequestInputError(ValueError):
    """A locally rejected request that must not be forwarded to a provider."""


@dataclass(frozen=True, slots=True)
class LocalOperationalIntent:
    """A closed, deterministic intent whose identity material stays local."""

    envelope: IntentEnvelope
    target_query: str | None = None


def _local_envelope(
    function_id: str,
    *,
    action_class: ActionClass,
    sensitivity: Sensitivity,
    employee_id: str | None = None,
    query: str | None = None,
    parameters: dict[str, object] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    clarification: str | None = None,
) -> IntentEnvelope:
    return IntentEnvelope(
        intent=function_id.lower().replace("-", "_"),
        function_id=function_id,
        action_class=action_class,
        employee_id=employee_id,
        query=query,
        parameters=parameters or {},
        date_from=date_from,
        date_to=date_to,
        requires_clarification=clarification is not None,
        clarification_question=clarification,
        sensitivity=sensitivity,
        confidence=1.0,
    )


def is_capabilities_request(request: str) -> bool:
    """Return whether the user asks for the locally maintained capability matrix."""

    return _CAPABILITIES_MARKER.search(request) is not None


def is_general_hr_request(request: str) -> bool:
    """Recognize general HR discussion without treating ordinary channel chat as a command."""

    return _GENERAL_HR_TOPIC.search(request) is not None


def is_clock_request(request: str) -> bool:
    """Recognize a harmless clock question before it can enter DIC routing."""

    return _CLOCK_REQUEST.fullmatch(request.strip()) is not None


def is_casual_chat_request(request: str) -> bool:
    """Return whether a message is obvious small talk that needs no planner call."""

    return _CASUAL_CHAT_REQUEST.fullmatch(request.strip()) is not None


def is_operational_hr_request(request: str) -> bool:
    """Recognize requests that should enter the authorized DIC coordinator."""

    if is_capabilities_request(request):
        return True
    if (
        _DIRECT_EMPLOYEE_SEARCH.search(request) is not None
        or _BARE_EMPLOYEE_SEARCH.search(request) is not None
        or _EMPLOYEE_EXISTENCE_SEARCH.search(request) is not None
        or _EMPLOYEE_EXISTENCE_CHECK.search(request) is not None
        or _EMPLOYEE_STATUS_LIST_FOLLOWUP.search(request) is not None
        or _STATUS_ONLY_COUNT.search(request) is not None
        or _EMPLOYEE_SORT_REQUEST.search(request) is not None
        or _EMPLOYEE_GROUP_FILTER.search(request) is not None
        or (
            _EMPLOYEE_PAGE_REQUEST.search(request) is not None
            and _EMPLOYEE_TERM.search(request) is not None
        )
    ):
        return True
    if is_payroll_presence_request(request):
        return True
    if is_payroll_comparison_request(request):
        return True
    if _PAYROLL_TERM.search(request) is not None:
        return True
    if (
        _NET_PAY_REQUEST.search(request) is not None
        or _COLLOQUIAL_PAY_REQUEST.search(request) is not None
        or _DIRECT_STIPEND_PAY_REQUEST.search(request) is not None
        or _DIRECT_PAY_LOOKUP_REQUEST.search(request) is not None
    ):
        return True
    if _NOTIFICATION_TERM.search(request) is not None:
        return True
    if (
        _PROFILE_TERM.search(request) is not None
        or _PROFILE_TARGET.search(request) is not None
        or _CONVERSATIONAL_PROFILE_TARGET.search(request) is not None
    ):
        return True
    if any(
        pattern.search(request) is not None
        for pattern in (
            _LEAVE_BALANCE_TARGET,
            _LEAVE_BALANCE_SUBJECT_TARGET,
            _ROLE_SUBJECT_TARGET,
            _TIME_SUBJECT_TARGET,
            _RESOURCE_FOR_TARGET,
            _LEAVE_BALANCE_SUMMARY_TARGET,
            _CONTRACT_SUBJECT_TARGET,
            _MATURATION_SUBJECT_TARGET,
        )
    ):
        return True
    if _BARE_RESOURCE_TARGET.search(request) is not None and any(
        pattern.search(request) is not None for pattern, _, _ in _LOCAL_RESOURCE_TERMS
    ):
        return True
    if (
        _ACTIVATE_ACTION.search(request) is not None
        or _DEACTIVATE_ACTION.search(request) is not None
    ):
        return True
    if (
        _EXPORT_FORMAT.search(request) is not None
        and _EXPORT_ACTION.search(request) is not None
        and (
            _EMPLOYEE_TERM.search(request) is not None
            or re.search(r"\bcontratt\w*\b", request, re.IGNORECASE) is not None
        )
    ):
        return True
    return (
        _OPERATIONAL_HR_OBJECT.search(request) is not None
        and _OPERATIONAL_HR_ACTION.search(request) is not None
    )


def is_payroll_comparison_request(request: str) -> bool:
    """Recognize bounded workforce payroll analytics without requiring a person target."""

    return _PAYROLL_COMPARISON.search(request) is not None


def payroll_comparison_parameters(request: str, *, today: date) -> dict[str, object]:
    """Derive closed comparison semantics locally; identities never reach the planner."""

    if not is_payroll_comparison_request(request):
        raise HrRequestInputError("request is not a payroll comparison")
    explicit_limit = _PAYROLL_COMPARISON_LIMIT.search(request)
    if _PAYROLL_COMPARISON_AVERAGE.search(request) is not None:
        analysis = "average"
        limit = 1
    elif _PAYROLL_COMPARISON_MINIMUM.search(request) is not None:
        analysis = "minimum"
        limit = 1
    elif _PAYROLL_COMPARISON_RANKING.search(request) is not None:
        analysis = "ranking"
        limit = 10
    elif explicit_limit is not None:
        analysis = "ranking"
        limit = int(explicit_limit.group("limit"))
    else:
        analysis = "maximum"
        limit = 1
    period = local_payroll_presence_period(request, today=today)
    parameters: dict[str, object] = {
        "analysis": analysis,
        "limit": limit,
        "status": _requested_status(request),
        "include_net": True,
    }
    if period is None:
        parameters["latest_paid"] = True
    else:
        parameters["year"], parameters["month"] = period
    return parameters


def _requested_status(request: str) -> Literal["active", "inactive", "all"]:
    folded = request.casefold()
    if "disattiv" in folded or "inattiv" in folded or "cessat" in folded:
        return "inactive"
    if "attiv" in folded:
        return "active"
    return "all"


def _export_format(request: str) -> Literal["pdf", "docx", "xlsx"] | None:
    match = _EXPORT_FORMAT.search(request)
    if match is None:
        return None
    raw = match.group("format").casefold()
    if raw in {"xlsx", "excel", "foglio di calcolo"}:
        return "xlsx"
    if raw == "pdf":
        return "pdf"
    return "docx"


def local_payroll_presence_period(request: str, *, today: date) -> tuple[int, int] | None:
    """Resolve only a named payroll month locally; a provider never infers the period."""

    month_match = _PAYROLL_MONTH.search(request)
    if month_match is None:
        return None
    year_match = _PAYROLL_YEAR.search(request)
    year = int(year_match.group(1)) if year_match is not None else today.year
    return year, _MONTH_NUMBER_BY_NAME[month_match.group(1).casefold()]


def is_payroll_presence_request(request: str) -> bool:
    """Recognize an aggregate, read-only question about a monthly payroll presence."""

    return (
        _PAYROLL_TERM.search(request) is not None
        and _PAYROLL_COLLECTIVE.search(request) is not None
    )


def _status_target(request: str) -> tuple[str | None, str | None]:
    explicit = _EXPLICIT_EMPLOYEE_ID.search(request) or _NUMERIC_EMPLOYEE_TARGET.search(request)
    if explicit is not None:
        try:
            return validate_employee_id(explicit.group(1)), None
        except InputValidationError as exc:
            raise HrRequestInputError("explicit Employee ID has an invalid format") from exc
    target = _STATUS_TARGET.search(request)
    if target is None:
        return None, None
    value = _MOTIVATION.sub("", target.group(1)).strip(" .,:;!?\"'")
    value = re.sub(r"(?i)^con\s+id\s+", "", value).strip()
    if not value:
        return None, None
    if len(value) > 128 or _TECHNICAL_TARGET.search(value):
        raise HrRequestInputError("employee target is invalid")
    return None, " ".join(value.split())


def _resource_target(request: str) -> str | None:
    """Extract one local employee reference for a closed read family.

    The extracted value never leaves the local process.  Patterns are deliberately tied to a
    recognized DIC resource so ordinary HR prose cannot become an accidental person lookup.
    """

    for pattern in (
        _NAMED_EMPLOYEE_TARGET,
        _DOCUMENT_CONTEXT_TARGET,
        _RESOURCE_OF_TARGET,
        _PROFILE_TARGET,
        _CONVERSATIONAL_PROFILE_TARGET,
        _LEAVE_BALANCE_TARGET,
        _LEAVE_BALANCE_SUBJECT_TARGET,
        _LEAVE_BALANCE_SUMMARY_TARGET,
        _ROLE_SUBJECT_TARGET,
        _TIME_SUBJECT_TARGET,
        _CONTRACT_SUBJECT_TARGET,
        _MATURATION_SUBJECT_TARGET,
        _RESOURCE_FOR_TARGET,
    ):
        match = pattern.search(request)
        if match is None:
            continue
        raw_candidate = next((group for group in match.groups() if group is not None), None)
        if raw_candidate is None:
            continue
        candidate = " ".join(raw_candidate.strip(" .,:;!?\"'").split())
        if (
            candidate
            and candidate.casefold() not in _GENERIC_TARGET_WORDS
            and len(candidate) <= 128
            and _TECHNICAL_TARGET.search(candidate) is None
        ):
            return candidate
    return None


def parse_local_operational_intent(
    request: str,
    *,
    today: date,
) -> LocalOperationalIntent | None:
    """Parse high-confidence daily HR requests without sending identity data to a model.

    This parser intentionally covers only closed operations. Anything else remains eligible for
    the existing minimized intent router; it never manufactures a DIC URL or a free-form action.
    """

    text = " ".join(request.strip().split())
    if not text:
        return None
    has_explicit_employee_id = (
        _EXPLICIT_EMPLOYEE_ID.search(text) is not None
        or _NUMERIC_EMPLOYEE_TARGET.search(text) is not None
    )

    deactivate = _DEACTIVATE_ACTION.search(text) is not None
    activate = _ACTIVATE_ACTION.search(text) is not None and not deactivate
    notification_state = _NOTIFICATION_STATE.search(text)
    if notification_state is not None:
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-NOTIF-002",
                action_class=ActionClass.PREPARE_WRITE,
                sensitivity=Sensitivity.HIGH,
                parameters={
                    "notification_id": int(notification_state.group(1)),
                    "read": notification_state.group(2) is None,
                },
            )
        )

    if _NOTIFICATION_TERM.search(text) is not None:
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-NOTIF-001",
                action_class=ActionClass.READ,
                sensitivity=Sensitivity.HIGH,
                parameters={
                    "unread_only": re.search(
                        r"\b(?:non\s+lett[aei]|nuov[ei]|da\s+leggere)\b",
                        text,
                        re.I,
                    )
                    is not None
                },
            )
        )

    direct_employee_search = _DIRECT_EMPLOYEE_SEARCH.search(text)
    existence_employee_search = _EMPLOYEE_EXISTENCE_SEARCH.search(text)
    existence_employee_check = _EMPLOYEE_EXISTENCE_CHECK.search(text)
    bare_employee_search = _BARE_EMPLOYEE_SEARCH.search(text)
    if bare_employee_search is not None:
        bare_query = bare_employee_search.group(1)
        if (
            _OPERATIONAL_HR_OBJECT.search(bare_query) is not None
            or _EMPLOYEE_TERM.search(bare_query) is not None
            or _PAYROLL_TERM.search(bare_query) is not None
            or _NOTIFICATION_TERM.search(bare_query) is not None
            or any(
                pattern.search(bare_query) is not None for pattern, _, _ in _LOCAL_RESOURCE_TERMS
            )
        ):
            bare_employee_search = None
    employee_search = (
        direct_employee_search
        or existence_employee_search
        or existence_employee_check
        or bare_employee_search
    )
    if employee_search is not None:
        query = " ".join(employee_search.group(1).strip(" .,:;!?\"'").split())
        if not query or len(query) > 128 or _TECHNICAL_TARGET.search(query) is not None:
            raise HrRequestInputError("employee search target is invalid")
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-SEARCH-001",
                action_class=ActionClass.SEARCH,
                sensitivity=Sensitivity.MEDIUM,
                query=query,
                parameters={"status": "all"},
            )
        )

    if _EMPLOYEE_STATUS_LIST_FOLLOWUP.search(text) is not None:
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-READ-001",
                action_class=ActionClass.READ,
                sensitivity=Sensitivity.MEDIUM,
                parameters={
                    "status": _requested_status(text),
                    "view": "ascii",
                    "include_all": True,
                },
            )
        )

    if _STATUS_ONLY_COUNT.search(text) is not None:
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-READ-001",
                action_class=ActionClass.READ,
                sensitivity=Sensitivity.LOW,
                parameters={"status": _requested_status(text), "view": "count"},
            )
        )

    sort_match = _EMPLOYEE_SORT_REQUEST.search(text)
    if sort_match is not None:
        sort_field = {
            "nome": "name",
            "cognome": "name",
            "matricola": "payroll_number",
            "stato": "status",
            "contratto": "contract",
            "scadenza": "contract",
        }[sort_match.group("field").casefold()]
        tail = sort_match.group("tail").casefold()
        direction = (
            "desc"
            if re.search(r"\b(?:decrescente|discendente|dal\s+pi[uù]\s+recente)\b", tail)
            else "asc"
        )
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-SORT-001",
                action_class=ActionClass.FILTER,
                sensitivity=Sensitivity.MEDIUM,
                parameters={
                    "status": _requested_status(text),
                    "sort_by": sort_field,
                    "sort_direction": direction,
                    "view": "ascii",
                    "include_all": True,
                },
            )
        )

    group_match = _EMPLOYEE_GROUP_FILTER.search(text)
    if group_match is not None:
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-FILTER-001",
                action_class=ActionClass.FILTER,
                sensitivity=Sensitivity.MEDIUM,
                parameters={
                    "status": _requested_status(text),
                    "group": group_match.group("group"),
                    "view": "ascii",
                    "include_all": True,
                },
            )
        )

    page_match = _EMPLOYEE_PAGE_REQUEST.search(text)
    if page_match is not None and _EMPLOYEE_TERM.search(text) is not None:
        page_raw = next(group for group in page_match.groups() if group is not None).casefold()
        page = int(page_raw) if page_raw.isdigit() else _PAGE_NUMBER_BY_WORD[page_raw]
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-PAGE-001",
                action_class=ActionClass.FILTER,
                sensitivity=Sensitivity.MEDIUM,
                parameters={"status": _requested_status(text), "page": page, "page_size": 25},
            )
        )

    if activate or deactivate:
        employee_id, target_query = _status_target(text)
        motivation_match = _MOTIVATION.search(text)
        motivation = motivation_match.group(1).strip() if motivation_match is not None else None
        clarification = None
        if employee_id is None and target_query is None:
            clarification = "Indica l'Employee ID oppure un nome e cognome da cercare."
        elif deactivate and motivation is None:
            clarification = "Indica anche una motivazione, ad esempio `motivo: cessazione`."
        parameters = {"motivation": motivation} if motivation is not None else {}
        function_id = "EMP-STATUS-001" if deactivate else "EMP-STATUS-002"
        return LocalOperationalIntent(
            _local_envelope(
                function_id,
                action_class=ActionClass.PREPARE_WRITE,
                sensitivity=Sensitivity.CRITICAL if deactivate else Sensitivity.HIGH,
                employee_id=employee_id,
                parameters=parameters,
                clarification=clarification,
            ),
            target_query=target_query,
        )

    if is_payroll_comparison_request(text):
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-PAY-002",
                action_class=ActionClass.READ,
                sensitivity=Sensitivity.HIGH,
                parameters=payroll_comparison_parameters(text, today=today),
            )
        )

    colloquial_pay = _COLLOQUIAL_PAY_REQUEST.search(text) is not None
    direct_stipend_pay = _DIRECT_STIPEND_PAY_REQUEST.search(text) is not None
    if _NET_PAY_REQUEST.search(text) is not None or colloquial_pay or direct_stipend_pay:
        employee_id, _ = _status_target(text)
        latest_paid = (
            re.search(
                r"\b(?:ultim[oa]\s+(?:mese\s+pagat[oa]|busta\s+paga|cedolino)|"
                r"nett[oa]\s+(?:dell['\u2019]?|del\s+)?ultim[oa]\s+mese)\b",
                text,
                re.I,
            )
            is not None
        )
        pay_target_query: str | None = None
        if employee_id is None:
            target = (
                _LATEST_PAY_TARGET.search(text)
                if latest_paid
                else (
                    (
                        _SUBJECT_FIRST_COLLOQUIAL_PAY_TARGET.search(text)
                        or _COLLOQUIAL_PAY_TARGET.search(text)
                    )
                    if colloquial_pay
                    else (
                        (_DIRECT_STIPEND_PAY_TARGET.search(text) or _NET_PAY_TARGET.search(text))
                        if direct_stipend_pay
                        else _NET_PAY_TARGET.search(text)
                    )
                )
            )
            if target is not None:
                candidate = " ".join(target.group(1).strip(" .,:;!?\"'").split())
                candidate = re.sub(
                    r"(?i)^(?:a|di|nel|del|della|per)\s+",
                    "",
                    candidate,
                ).strip()
                if (
                    candidate
                    and len(candidate) <= 128
                    and _TECHNICAL_TARGET.search(candidate) is None
                ):
                    pay_target_query = candidate
        period = None if latest_paid else local_payroll_presence_period(text, today=today)
        if period is None and not latest_paid:
            previous = today.replace(day=1) - timedelta(days=1)
            period = (previous.year, previous.month)
        if not latest_paid and period is None:
            raise RuntimeError("payroll period normalization failed")
        payroll_parameters: dict[str, object] = {
            "latest_paid": True,
            "include_net": True,
        }
        if not latest_paid:
            if period is None:
                raise RuntimeError("payroll period normalization failed")
            payroll_parameters = {
                "year": period[0],
                "month": period[1],
                "include_net": True,
            }
        clarification = None
        if employee_id is None and pay_target_query is None:
            clarification = "Indica l'Employee ID oppure un nome da cercare."
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-PAY-001",
                action_class=ActionClass.READ,
                sensitivity=Sensitivity.HIGH,
                employee_id=employee_id,
                parameters=payroll_parameters,
                clarification=clarification,
            ),
            target_query=pay_target_query,
        )

    export_format = _export_format(text)
    if export_format is not None and _EXPORT_ACTION.search(text) is not None:
        if not (_EMPLOYEE_TERM.search(text) or re.search(r"\bcontratt\w*\b", text, re.I)):
            return None
        dataset = "contracts_expiring" if re.search(r"\bscad\w*\b", text, re.I) else "employees"
        date_from, date_to = (None, None)
        if dataset == "contracts_expiring":
            interval = _supported_contract_interval(text, today=today)
            if interval is not None:
                date_from, date_to = interval
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-EXPORT-001",
                action_class=ActionClass.EXPORT,
                sensitivity=Sensitivity.HIGH,
                parameters={
                    "scope": "employees",
                    "format": export_format,
                    "dataset": dataset,
                    "status": _requested_status(text),
                    **({"date_from": date_from.isoformat()} if date_from else {}),
                    **({"date_to": date_to.isoformat()} if date_to else {}),
                },
            )
        )

    payroll_period = local_payroll_presence_period(text, today=today)
    if is_payroll_presence_request(text) and payroll_period is not None:
        year, month = payroll_period
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-PAY-002",
                action_class=ActionClass.READ,
                sensitivity=Sensitivity.HIGH,
                parameters={"year": year, "month": month},
            )
        )

    if _PAYROLL_TERM.search(text) is not None:
        employee_id, _ = _status_target(text)
        payroll_target_query: str | None = None
        if employee_id is None:
            target = _PAYROLL_DOCUMENT_TARGET.search(text)
            if target is not None:
                candidate = " ".join(target.group(1).strip(" .,:;!?\"'").split())
                if (
                    candidate
                    and len(candidate) <= 128
                    and _TECHNICAL_TARGET.search(candidate) is None
                ):
                    payroll_target_query = candidate
        payroll_request_parameters: dict[str, object]
        if payroll_period is None:
            payroll_request_parameters = {"latest_paid": True, "include_net": True}
        else:
            payroll_request_parameters = {
                "year": payroll_period[0],
                "month": payroll_period[1],
                "include_net": True,
            }
        clarification = None
        if employee_id is None and payroll_target_query is None:
            clarification = "Indica il nome o l'Employee ID del dipendente."
        return LocalOperationalIntent(
            _local_envelope(
                "EMP-PAY-001",
                action_class=ActionClass.READ,
                sensitivity=Sensitivity.HIGH,
                employee_id=employee_id,
                parameters=payroll_request_parameters,
                clarification=clarification,
            ),
            target_query=payroll_target_query,
        )

    resource_matches = [
        (function_id, sensitivity)
        for pattern, function_id, sensitivity in _LOCAL_RESOURCE_TERMS
        if pattern.search(text) is not None
    ]
    if _LEAVE_BALANCE_SUBJECT_TARGET.search(text) is not None and not any(
        function_id == "EMP-BAL-001" for function_id, _ in resource_matches
    ):
        resource_matches.append(("EMP-BAL-001", Sensitivity.HIGH))
    if (
        _LEAVE_BALANCE_TARGET.search(text) is not None
        or _LEAVE_BALANCE_SUMMARY_TARGET.search(text) is not None
    ):
        # In phrases such as "ferie e permessi maturati" the word "permessi" means leave,
        # not application permissions, while "maturati" describes the balance rather than a
        # separate maturations resource. Keep both historical meanings everywhere else.
        resource_matches = [match for match in resource_matches if match[0] == "EMP-BAL-001"]
    profile_requested = (
        _PROFILE_TERM.search(text) is not None
        or _PROFILE_TARGET.search(text) is not None
        or _CONVERSATIONAL_PROFILE_TARGET.search(text) is not None
    )
    resource_target_query = _resource_target(text)
    resource_read_requested = (
        len(resource_matches) == 1
        and (_RESOURCE_READ_ACTION.search(text) is not None or resource_target_query is not None)
        and not (
            resource_matches[0][0] == "EMP-CONTRACT-001" and _NEXT_MONTH.search(text) is not None
        )
    )
    if profile_requested or resource_read_requested:
        resource_employee_id: str | None = None
        explicit = _EXPLICIT_EMPLOYEE_ID.search(text) or _NUMERIC_EMPLOYEE_TARGET.search(text)
        if explicit is not None:
            try:
                resource_employee_id = validate_employee_id(explicit.group(1))
            except InputValidationError as exc:
                raise HrRequestInputError("explicit Employee ID has an invalid format") from exc
            resource_target_query = None
        else:
            resource_target_query = _resource_target(text)
        function_id = "EMP-READ-002" if profile_requested else resource_matches[0][0]
        sensitivity = Sensitivity.HIGH if profile_requested else resource_matches[0][1]
        resource_date_from: date | None = None
        resource_date_to: date | None = None
        if function_id == "EMP-CONTRACT-001":
            interval = _supported_contract_interval(text, today=today)
            if interval is not None:
                resource_date_from, resource_date_to = interval
        requires_target = function_id != "EMP-CONTRACT-001" or resource_date_from is None
        clarification = (
            "Indica l'Employee ID oppure un nome da cercare."
            if (requires_target and resource_employee_id is None and resource_target_query is None)
            else None
        )
        resource_parameters: dict[str, object] = {}
        if function_id == "EMP-BAL-001":
            year_match = _PAYROLL_YEAR.search(text)
            resource_parameters["year"] = int(year_match.group(1)) if year_match else today.year
        if function_id == "EMP-DOC-001" and re.search(r"\b(?:attes[ao]|pending)\b", text, re.I):
            resource_parameters["status"] = "pending"
        return LocalOperationalIntent(
            _local_envelope(
                function_id,
                action_class=ActionClass.READ,
                sensitivity=sensitivity,
                employee_id=resource_employee_id,
                parameters=resource_parameters,
                date_from=resource_date_from,
                date_to=resource_date_to,
                clarification=clarification,
            ),
            target_query=resource_target_query,
        )

    if _EMPLOYEE_TERM.search(text) is not None:
        if _AGGREGATE_PATTERN.search(text) is not None:
            return LocalOperationalIntent(
                _local_envelope(
                    "EMP-READ-001",
                    action_class=ActionClass.READ,
                    sensitivity=Sensitivity.LOW,
                    parameters={"status": _requested_status(text), "view": "count"},
                )
            )
        if (
            _LIST_MARKER.search(text) is not None
            and not has_explicit_employee_id
            and not resource_matches
        ):
            return LocalOperationalIntent(
                _local_envelope(
                    "EMP-READ-001",
                    action_class=ActionClass.READ,
                    sensitivity=Sensitivity.MEDIUM,
                    parameters={
                        "status": _requested_status(text),
                        "view": "ascii",
                        "include_all": True,
                    },
                )
            )
    return None


def is_employee_aggregate_request(request: str) -> bool:
    """Return whether an employee-list request asks only for an aggregate."""

    return _AGGREGATE_PATTERN.search(request) is not None


def minimize_hr_router_request(request: str) -> tuple[str, str | None]:
    """Remove identity material before the already-redacted request reaches a provider.

    Only an explicitly labelled Employee ID can be restored locally after routing. Names are
    never resolved by the model and remain unsupported as authorization targets.
    """

    identifiers = {
        *(match.group(1) for match in _EXPLICIT_EMPLOYEE_ID.finditer(request)),
        *(match.group(1) for match in _NUMERIC_EMPLOYEE_TARGET.finditer(request)),
    }
    if len(identifiers) > 1:
        raise HrRequestInputError("a request can contain only one explicit Employee ID")
    explicit_employee_id = next(iter(identifiers), None)
    if explicit_employee_id is not None:
        invalid_identifier = False
        try:
            explicit_employee_id = validate_employee_id(explicit_employee_id)
        except InputValidationError:
            invalid_identifier = True
        if invalid_identifier:
            raise HrRequestInputError("explicit Employee ID has an invalid format")
    identity_replaced = _EXPLICIT_EMPLOYEE_ID.sub(
        f"employee id {_ROUTER_EMPLOYEE_PLACEHOLDER}",
        request,
    )
    identity_replaced = _NUMERIC_EMPLOYEE_TARGET.sub(
        f"employee id {_ROUTER_EMPLOYEE_PLACEHOLDER}",
        identity_replaced,
    )
    local_search = _LOCAL_SEARCH.search(identity_replaced)
    if local_search is not None:
        # The search value remains available to ``local_employee_search_query`` at the caller,
        # but even a name colliding with an HR/month word must never survive provider projection.
        identity_replaced = identity_replaced[: local_search.start(1)] + "[LOCAL_SEARCH_REDACTED]"
    projected: list[str] = []
    for token in _ROUTER_TOKEN.findall(identity_replaced):
        folded = token.casefold()
        canonical = _ROUTER_CANONICAL_TERMS.get(folded)
        if token == _ROUTER_EMPLOYEE_PLACEHOLDER:
            projected.append(token)
        elif canonical is not None:
            if not projected or projected[-1] != canonical:
                projected.append(canonical)
        elif folded in _ROUTER_FILLER:
            continue
        elif _ISO_DATE_TOKEN.fullmatch(token):
            projected.append(token)
        elif not projected or projected[-1] != "[TERM_REDACTED]":
            projected.append("[TERM_REDACTED]")
    if not projected:
        raise HrRequestInputError("request contains no routable HR terms")
    return " ".join(projected), explicit_employee_id


def is_minimized_hr_router_request(request: str) -> bool:
    """Prove that a planner request contains only canonical, identity-free tokens."""

    tokens = request.split()
    return (
        bool(tokens)
        and len(request) <= 4_000
        and all(
            token in _ROUTER_PROJECTED_TOKENS or _ISO_DATE_TOKEN.fullmatch(token) is not None
            for token in tokens
        )
    )


def local_employee_search_query(request: str) -> str | None:
    """Extract a bounded search value that stays local to the DIC browser boundary."""

    match = _LOCAL_SEARCH.search(request)
    if match is None:
        return None
    query = " ".join(match.group(1).split()).strip(" .,:;!?\"'")
    if not query or len(query) > 128:
        return None
    return query


def _month_interval(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    return first, date(year, month, monthrange(year, month)[1])


def _next_month_interval(today: date) -> tuple[date, date]:
    year = today.year + (1 if today.month == 12 else 0)
    month = 1 if today.month == 12 else today.month + 1
    return _month_interval(year, month)


def _supported_contract_interval(request: str, *, today: date) -> tuple[date, date] | None:
    if _NEXT_MONTH.search(request):
        return _next_month_interval(today)
    if _THIS_MONTH.search(request):
        return _month_interval(today.year, today.month)
    next_months = _NEXT_MONTHS.search(request)
    if next_months is not None:
        raw = next_months.group(1).casefold()
        months = int(raw) if raw.isdigit() else _MONTH_COUNT[raw]
        target_index = today.month - 1 + months
        target_year = today.year + target_index // 12
        target_month = target_index % 12 + 1
        target_day = min(today.day, monthrange(target_year, target_month)[1])
        return today, date(target_year, target_month, target_day)
    next_days = _NEXT_DAYS.search(request)
    if next_days is None:
        return None
    days = int(next_days.group(1))
    if not 1 <= days <= 366:
        return None
    return today, today + timedelta(days=days)


def local_contract_expiry_fallback_interval(
    request: str,
    projected_request: str,
    *,
    today: date,
) -> tuple[date, date] | None:
    """Recognize only the closed, locally resolvable contract-expiry read subset.

    The projected request contains canonical routing terms and no DIC result. Unknown terms,
    identity placeholders, other HR functions, and every write marker keep the request on the
    normal fail-closed provider path.
    """

    terms = frozenset(projected_request.split())
    if _NEGATED_REQUEST.search(request) is not None:
        return None
    if not _CONTRACT_EXPIRY_REQUIRED_TERMS.issubset(terms):
        return None
    if not terms.issubset(_CONTRACT_EXPIRY_ALLOWED_TERMS):
        return None
    next_month = _NEXT_MONTH.search(request) is not None
    this_month = _THIS_MONTH.search(request) is not None
    if next_month == this_month:
        return None
    interval = _supported_contract_interval(request, today=today)
    if interval is None:
        return None
    if next_month:
        required_period_terms = {"next_period", "calendar_month"}
    elif this_month:
        required_period_terms = {"current_period", "calendar_month"}
    else:
        return None
    if not required_period_terms.issubset(terms):
        return None
    return interval


def normalize_hr_intent(intent: IntentEnvelope, request: str, *, today: date) -> IntentEnvelope:
    """Apply closed local semantics that must not depend on provider inference."""

    updates: dict[str, object] = {}
    folded = request.casefold()

    if intent.function_id == "EMP-READ-001" and is_employee_aggregate_request(request):
        if "disattiv" in folded or "cessat" in folded:
            status = "inactive"
        elif "attiv" in folded:
            status = "active"
        else:
            # An unqualified total means the complete company headcount, not
            # a provider-inferred or UI-default active tab.
            status = "all"
        # Aggregate semantics are entirely local: provider pagination, sorting or filters must
        # never alter the company headcount requested by the user.
        updates["parameters"] = {"status": status}

    if intent.function_id == "EMP-CONTRACT-001":
        interval = _supported_contract_interval(request, today=today)
        if interval is not None:
            updates["date_from"], updates["date_to"] = interval

    if intent.function_id == "EMP-PAY-002":
        if is_payroll_comparison_request(request):
            updates["parameters"] = payroll_comparison_parameters(request, today=today)
        else:
            period = local_payroll_presence_period(request, today=today)
            if period is not None:
                year, month = period
                updates["parameters"] = {"year": year, "month": month}

    if intent.function_id == "EMP-PAY-001" and not any(
        key in intent.parameters for key in ("year", "month", "latest_paid")
    ):
        period = local_payroll_presence_period(request, today=today)
        updates["parameters"] = (
            {"year": period[0], "month": period[1], "include_net": True}
            if period is not None
            else {"latest_paid": True, "include_net": True}
        )

    return intent.model_copy(update=updates) if updates else intent


class SeniorHrPresenter:
    """Closed local copy variants; facts remain deterministic and typed."""

    def __init__(self, profile: BotLanguageProfile | None) -> None:
        self.profile = profile

    @property
    def enabled(self) -> bool:
        return self.profile is not None

    def employee_count(self, total: int, status: str) -> tuple[str, str]:
        if self.profile is None:
            return "Conteggio dipendenti", f"Totale nel filtro richiesto: {total}"
        if self.profile.language == "en":
            label = {
                "active": "active",
                "inactive": "inactive",
                "all": "overall",
            }.get(status, "filtered")
            noun = "employee" if total == 1 else "employees"
            description = (
                f"I checked Dipendenti in Cloud: the current {label} headcount is "
                f"**{total} {noun}**."
            )
            if self.profile.verbosity == "detailed":
                description += "\n\nThe figure comes from the current tenant-bound live view."
            return "Hotel HR headcount", description

        lead = "Certo — " if self.profile.tone in {"friendly", "empathetic"} else ""
        label = {
            "active": "dei dipendenti attivi",
            "inactive": "dei dipendenti disattivati",
            "all": "complessivo",
        }.get(status, "nel filtro richiesto")
        noun = "dipendente" if total == 1 else "dipendenti"
        description = (
            f"{lead}ho controllato Dipendenti in Cloud: l'organico {label} "
            f"risulta di **{total} {noun}**."
        )
        if self.profile.verbosity == "detailed":
            description += (
                "\n\nIl dato proviene dalla vista live del tenant verificato. "
                "Posso anche separare attivi e disattivati oppure ordinare l'elenco autorizzato."
            )
        return "Organico dell'hotel", description

    def employee_list(
        self,
        *,
        page: int,
        shown: int,
        total: int,
        has_next: bool,
    ) -> tuple[str, str]:
        if self.profile is None:
            return (
                "Dipendenti",
                f"Pagina {page}; mostrati {shown} su {total}; "
                f"pagina successiva: {'sì' if has_next else 'no'}",
            )
        if self.profile.language == "en":
            return (
                "Hotel team",
                f"I checked Dipendenti in Cloud: showing {shown} of {total} employees "
                f"on page {page}.",
            )
        lead = "Certo — " if self.profile.tone in {"friendly", "empathetic"} else ""
        description = (
            f"{lead}ho consultato l'organico live su Dipendenti in Cloud: "
            f"in questa pagina mostro **{shown} dipendenti su {total}**."
        )
        if has_next:
            description += " Sono disponibili altre pagine autorizzate."
        if self.profile.verbosity == "detailed":
            description += (
                "\n\nI dati identificativi sono minimizzati; stato, mansione, contratto e "
                "collocazione restano quelli letti dal tenant verificato."
            )
        return "Il team dell'hotel", description

    def payroll_comparison(
        self,
        *,
        analysis: Literal["maximum", "minimum", "ranking", "average"],
        scanned: int,
        with_net: int,
        year: int | None,
        month: int | None,
    ) -> tuple[str, str]:
        """Present a complete local payroll comparison in a natural HR voice."""

        period = (
            f"{month:02d}/{year}"
            if month is not None and year is not None
            else "l'ultimo cedolino netto disponibile per ciascun dipendente"
        )
        if self.profile is not None and self.profile.language == "en":
            label = {
                "maximum": "Highest net payroll",
                "minimum": "Lowest net payroll",
                "ranking": "Net payroll ranking",
                "average": "Average net payroll",
            }[analysis]
            return (
                label,
                f"I checked {period} for the complete authorized roster: "
                f"{with_net} comparable payrolls across {scanned} employees.",
            )
        label = {
            "maximum": "Netto più alto",
            "minimum": "Netto più basso",
            "ranking": "Classifica degli ultimi netti",
            "average": "Media degli ultimi netti",
        }[analysis]
        lead = (
            "Certo — "
            if self.profile is None or self.profile.tone in {"friendly", "empathetic"}
            else ""
        )
        description = (
            f"{lead}ho controllato {period} direttamente su Dipendenti in Cloud per "
            f"l'intero elenco autorizzato: **{with_net} cedolini confrontabili su "
            f"{scanned} dipendenti analizzati**."
        )
        if self.profile is not None and self.profile.verbosity == "detailed":
            description += (
                " Il confronto usa il netto esposto dalla risposta payroll verificata; "
                "i record senza un netto disponibile non entrano nel calcolo."
            )
        return label, description

    def operational_status(self, operational: bool) -> tuple[str, str]:
        if self.profile is None:
            return "Stato BH-DiC", "Stato operativo redatto."
        if self.profile.language == "en":
            return (
                "BH-DiC status",
                "I am online and ready to assist HR."
                if operational
                else "I am online, but the verified DIC session is currently unavailable.",
            )
        if operational:
            return (
                "Il tuo partner HR è operativo",
                "Sono online e la sessione tenant di Dipendenti in Cloud è verificata. "
                "Posso interpretare richieste HR autorizzate e controllare i dati live.",
            )
        return (
            "Assistente online, DIC non disponibile",
            "Resto connesso a Discord, ma la sessione tenant DIC non è al momento verificata. "
            "Le letture HR falliranno in sicurezza finché un amministratore non la ripristina.",
        )

    def contract_summary(
        self,
        *,
        date_from: date | None,
        date_to: date | None,
        found: int,
        shown: int,
        unparseable: int = 0,
    ) -> tuple[str, str]:
        interval = f"{date_from or 'inizio'} → {date_to or 'fine'}"
        if self.profile is None:
            return "Contratti e scadenze", f"Intervallo: {interval}"
        if self.profile.language == "en":
            description = (
                f"I checked the contract calendar for **{interval}**: "
                f"**{found}** expiring contract(s), {shown} shown."
            )
            if unparseable:
                description += (
                    f" {unparseable} record(s) had an unsupported date and were excluded."
                )
            return "Contract deadlines", description
        if found == 0:
            description = (
                f"Ho controllato il calendario contratti per **{interval}**: "
                "non risultano scadenze nel periodo."
            )
        else:
            description = (
                f"Ho controllato il calendario contratti per **{interval}**: "
                f"ho trovato **{found} scadenze** e ne mostro {shown}."
            )
        if self.profile.verbosity == "detailed":
            description += (
                "\n\nI dettagli individuali restano visibili solo al richiedente HR autorizzato."
            )
        if unparseable:
            description += (
                f"\n\nAttenzione: {unparseable} record con data non interpretabile "
                "sono stati esclusi dal conteggio."
            )
        return "Scadenze contrattuali", description


__all__ = [
    "HrRequestInputError",
    "SeniorHrPresenter",
    "is_employee_aggregate_request",
    "is_minimized_hr_router_request",
    "is_payroll_comparison_request",
    "is_payroll_presence_request",
    "local_contract_expiry_fallback_interval",
    "local_employee_search_query",
    "local_payroll_presence_period",
    "minimize_hr_router_request",
    "normalize_hr_intent",
    "payroll_comparison_parameters",
]
