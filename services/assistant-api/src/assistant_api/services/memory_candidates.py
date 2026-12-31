"""Derive reviewable preferences only from authenticated, completed chat evidence."""
from dataclasses import dataclass
import re
from typing import Annotated
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import exists, select
from sqlalchemy.dialects.sqlite import insert

from assistant_api.core.errors import ForbiddenError
from assistant_api.models import MemoryEntry, MemoryOperation, MemoryScope, MemoryVersion, NexusRun
from assistant_api.models.memory import MemoryCandidateEvidence

MAX_RELATED_ENTRIES = 8
OMITTED = '〔已省略个人偏好〕'
_BREAK = re.compile(r'([。！？；，;!?\n]|,(?!\d))')
_PREFERENCE = re.compile(r'喜欢|偏好|偏爱|习惯|倾向|优先选|更愿意')
_DECLINE_SAVE = re.compile(r'(?:不要|不用|无需|别|不必|不许|禁止)\s*(?:再|帮我|给我|永久|长期)?\s*(?:记住|记下|保存为记忆|存入记忆|写入记忆)')
_REVIEW_LABEL = r'(?:AI\s*(?:生成|改写)|待(?:用户|本人|你)?确认|等待(?:用户|本人|你)?确认|尚未生效|暂未生效|未生效|待确认的?候选(?:项)?)'
_REVIEW_NOTES = rf'{_REVIEW_LABEL}(?:[\s，,、；;·/]+{_REVIEW_LABEL})*'
_REVIEW_SUFFIX = re.compile(
    rf'\s*(?:[（(【\[]\s*{_REVIEW_NOTES}\s*[）)】\]]|[，,；;。]\s*{_REVIEW_NOTES})\s*([。.!！]?)$',
    re.IGNORECASE,
)
NonblankQuote = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ExtractedCandidate(BaseModel):
    """Require a precise source; related entries flag duplication or conflict for conservative deferral."""
    model_config = ConfigDict(extra='forbid')
    source_run_id: str = Field(min_length=1, max_length=36)
    source_quote: NonblankQuote
    text: NonblankQuote
    related_entry_ids: list[str] = Field(default_factory=list, max_length=MAX_RELATED_ENTRIES)


def _normalized(text):
    """Ignore punctuation, letter case and spacing when comparing excerpts from one utterance."""
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text).casefold())


def declined_memory_quote(message, quote):
    """Veto an explicit refusal in the cited clause, even if a proposed quote omits the negative verb."""
    if not quote:
        return False
    # A refusal cannot grant permission. Positive intent still needs the existing source and action checks.
    if _DECLINE_SAVE.search(quote):
        return True
    for clause in _BREAK.split(message)[::2]:
        if _DECLINE_SAVE.search(clause) and (quote in clause or clause in quote):
            return True
    return False


def memory_fact_text(text, source):
    """Remove only model-added review annotations, never an owner's wording or the original quote."""
    origin = source or {}
    if origin.get('text_origin') == 'retained_content':
        origin = origin.get('original_source') or {}
    if (not text or origin.get('proposed_by') != 'ai' or origin.get('text_origin') != 'model_rewrite'
            or text in (origin.get('source_quote') or '')):
        return text
    fact = text.strip()
    while match := _REVIEW_SUFFIX.search(fact):
        prefix = fact[:match.start()].rstrip()
        if not _normalized(prefix):
            break
        fact = prefix + (match[1] if prefix[-1] not in '。.!！' else '')
    return fact


def _same_excerpt(left, right):
    """Match nested quotes or overlapping ends, never just a shared preamble like '我一般喜欢'."""
    left, right = _normalized(left), _normalized(right)
    if not left or not right:
        return False
    if left in right or right in left:
        return True
    shorter = min(len(left), len(right))
    minimum = max(4, (shorter * 2 + 2) // 3)
    return any(left.endswith(right[:size]) or right.endswith(left[:size])
               for size in range(shorter - 1, minimum - 1, -1))


def _subject_terms(text):
    """Require adjacent characters of evidence, not a single shared character or preference verb."""
    content = re.sub(r'一般|通常|用户|个人|[我你]', '', _PREFERENCE.sub('', _normalized(text)))
    return set(zip(content, content[1:]))


def _quote_parts(text, quote):
    """Limit a broad citation to the preference it describes, keeping separate preferences independent."""
    parts = [part.strip() for part in _BREAK.split(quote)[::2] if _normalized(part)]
    if len(parts) < 2:
        return parts
    indicated = [part for part in parts if _PREFERENCE.search(part)]
    anchors = _subject_terms(text)
    matched = [part for part in (indicated or parts) if anchors & _subject_terms(part)]
    return matched or indicated or parts


@dataclass(frozen=True)
class SourcePreference:
    """A transient, owner-checked observation. A pending command has no reviewable entry yet."""
    text: str
    quote: str
    entry: MemoryEntry | None = None

    def matches(self, text, quote):
        """Compare verbatim evidence before relying on potentially rewritten model wording."""
        return bool(self.text and _normalized(self.text) == _normalized(text)) or any(
            _same_excerpt(first, second)
            for first in _quote_parts(self.text, self.quote)
            for second in _quote_parts(text, quote)
        )


def _source_quote(body, run_id):
    """Recover the original user quote after a confirmation, correction or rejection."""
    source = body.get('source') or body.get('_source') or {}
    for origin in (source, source.get('original_source')):
        if isinstance(origin, dict) and origin.get('local_run_id') == run_id and origin.get('source_quote'):
            return origin['source_quote']
    return ''


def _related_preference(clause, fragments):
    """Match a reworded preference or a short alias against what follows the preference verb."""
    cue = _PREFERENCE.search(clause)
    if not cue and len(_normalized(clause)) != 2:
        return False
    # A two-character alias can name the choice itself. A word before the verb may just be the
    # topic (e.g. the hotel in a room preference), so do not hide every short substring.
    subject = _subject_terms(clause[cue.end():] if cue else clause)
    for fragment in fragments:
        original = _PREFERENCE.search(fragment)
        if original and subject & _subject_terms(fragment[original.end():]):
            return True
    return False


def _preference_choices(fragments):
    """Extract just the selected object so a rewritten answer can name it before or without a verb."""
    choices = set()
    for fragment in fragments:
        cue = _PREFERENCE.search(fragment)
        if not cue:
            continue
        # Never use the domain that precedes the verb (e.g. 酒店) as a reason to hide a price.
        choice = fragment[cue.end():].strip(' 「」“”‘’、。！？')
        if len(_normalized(choice)) >= 2:
            choices.add(choice)
        short = re.sub(r'^(?:选择|选用|选|坐|用)', '', choice)
        if len(_normalized(short)) >= 2:
            choices.add(short)
    return tuple(sorted(choices, key=lambda choice: (-len(choice), choice)))


@dataclass(frozen=True)
class PreferenceMask:
    """Apply only to outbound projections. IDs, statuses and the saved chat remain unchanged."""
    fragments: tuple[str, ...] = ()
    unknown: bool = False
    choices: tuple[str, ...] = ()

    @classmethod
    def for_sources(cls, evidence, run_ids):
        """Use each rejected or reserved span once, longest first, across all sources of this field."""
        fragments = set()
        for run_id in run_ids:
            for pref in evidence.get(run_id, ()):
                if pref.entry is None or pref.entry.status == 'forgotten':
                    fragments.update(_quote_parts(pref.text, pref.quote))
                    fragments.update(_quote_parts(pref.quote, pref.text))
        return cls(tuple(sorted(fragments, key=lambda text: (-len(text), text))),
                   choices=_preference_choices(fragments))

    def redact(self, text, *, generated=False):
        """Mask all mentions in the same source, using broader paraphrase matching only in generated text."""
        if not text:
            return text
        if self.unknown:
            return OMITTED
        if not self.fragments:
            return text
        pieces = _BREAK.split(text)
        for index in range(0, len(pieces), 2):
            clause = pieces[index]
            if not clause.strip():
                continue
            for fragment in self.fragments:
                if fragment in clause:
                    clause = clause.replace(fragment, OMITTED)
                elif len(_normalized(clause)) >= 3 and _same_excerpt(clause, fragment):
                    # Punctuation or spacing changed; never disclose the remainder of this clause.
                    clause = OMITTED
                    break
            if generated and OMITTED not in clause and _related_preference(clause, self.fragments):
                clause = OMITTED
            # A choice can recur in both a user formatting instruction and the generated answer.
            if clause != OMITTED:
                for choice in self.choices:
                    if choice in clause:
                        clause = clause.replace(choice, OMITTED)
                    if _normalized(choice) in _normalized(clause):
                        # Full-width, punctuation or whitespace variations must not bypass the mask.
                        clause = OMITTED
                        break
            pieces[index] = clause
        return ''.join(pieces)

    def project(self, value, *, key=''):
        """Cover nested card, choice and receipt text without breaking source and entity references."""
        if not self.fragments and not self.unknown:
            return value
        if isinstance(value, dict):
            return {name: self.project(field, key=name) for name, field in value.items()}
        if isinstance(value, list):
            return [self.project(field, key=key) for field in value]
        if (not isinstance(value, str) or key.endswith(('_id', '_ids'))
                or key in {'id', 'origin', 'kind', 'status', 'outcome', 'operation', 'read_full_message_with'}):
            return value
        return self.redact(value, generated=key != 'user_message')


async def preference_masks(db, user_id, run_ids, *, evidence=None):
    """Prepare one page of masks. Unindexed pre-upgrade rejections require a conservative projection."""
    ids = set(run_ids)
    if not ids:
        return {}
    if await has_unindexed_memory(db, user_id, forgotten_only=True):
        return dict.fromkeys(ids, PreferenceMask(unknown=True))
    if evidence is None:
        evidence = await source_preferences(db, user_id, ids)
    return {run_id: PreferenceMask.for_sources(evidence, [run_id]) for run_id in ids}


async def _additional_quotes(db, store, user_id, missing):
    """Recover later citations by checking this page's own clauses against their private equality indexes.

    Reusing a proposal never rewrites its original encrypted source. A later run can therefore have
    an evidence link but no quote in the current body. Read only those linked runs for this owner.
    """
    from assistant_api.services.conversation_history import scrub

    evidence = MemoryCandidateEvidence
    rows = await db.execute(select(evidence.source_run_id, evidence.entry_id, evidence.content_identifier)
        .where(evidence.user_id == user_id, evidence.source_run_id.in_(missing)))
    by_source = {}
    for run_id, entry_id, identifier in rows:
        if entry_id in missing[run_id]:
            by_source.setdefault(run_id, {}).setdefault(identifier, set()).add(entry_id)
    context = NexusRun.context_json
    messages = await db.execute(select(NexusRun.local_run_id, context['text'].as_string(),
                                       context['api_flow']['text'].as_string()).where(
        NexusRun.user_id == user_id, NexusRun.local_run_id.in_(missing)))
    found = {}
    for run_id, text, flow_text in messages:
        message = scrub(text or flow_text or '')
        clauses = _BREAK.split(message)
        for index in range(0, len(clauses), 2):
            phrase = clauses[index].strip()
            if not phrase:
                continue
            for variant in {phrase, ''.join(clauses[index:index + 2]).strip()}:
                for entry_id in by_source[run_id].get(store.content_identifier(user_id, variant), ()):
                    found.setdefault((run_id, entry_id), set()).add(phrase)
        # A legacy citation can be a substring of a longer clause. If the exact boundary is lost,
        # mask the matching sentence fragment, keeping independent price and pickup clauses available.
        for entry_id, (_, wording) in missing[run_id].items():
            if (run_id, entry_id) not in found:
                found[run_id, entry_id] = _quote_parts(wording, message)
    return found


async def source_preferences(db, user_id, run_ids, *, store=None, statuses=('forgotten',), pending=False):
    """Decrypt only entries indexed to this owner and these sources, plus their queued commands if requested."""
    from assistant_api.services.memory_repository import for_session
    ids = {identity for identity in run_ids if identity}
    by_run = {identity: [] for identity in ids}
    if not ids:
        return by_run
    links = select(MemoryCandidateEvidence.source_run_id, MemoryCandidateEvidence.entry_id).where(
        MemoryCandidateEvidence.user_id == user_id, MemoryCandidateEvidence.source_run_id.in_(ids)
    ).distinct().subquery()
    matches = await db.execute(select(links.c.source_run_id, MemoryEntry).join(
        MemoryEntry, MemoryEntry.entry_id == links.c.entry_id).where(
        MemoryEntry.user_id == user_id, MemoryEntry.status.in_(statuses)
    ).order_by((MemoryEntry.status == 'forgotten').desc(), MemoryEntry.entry_id))
    missing = {}
    opened = {}
    for run_id, entry in matches:
        store = store or for_session(db)
        if entry.entry_id not in opened:
            opened[entry.entry_id] = store.decrypt(user_id, entry.body)
        body = opened[entry.entry_id]
        quote = _source_quote(body, run_id)
        wording = memory_fact_text(body.get('text') or '', body.get('source'))
        if quote:
            by_run[run_id].append(SourcePreference(wording, quote, entry))
        else:
            missing.setdefault(run_id, {})[entry.entry_id] = (entry, wording)
    if missing:
        quotes = await _additional_quotes(db, store, user_id, missing)
        for run_id, entries in missing.items():
            for entry_id, (entry, text) in entries.items():
                quote = '。'.join(sorted(quotes.get((run_id, entry_id), ())))
                by_run[run_id].append(SourcePreference(text, quote, entry))
    if pending:
        commands = await db.scalars(select(MemoryOperation).where(
            MemoryOperation.user_id == user_id, MemoryOperation.local_run_id.in_(ids),
            MemoryOperation.status.in_(('awaiting_answer', 'ready'))))
        for operation in commands:
            body = (store or for_session(db)).decrypt(user_id, operation.request_body)
            quote = _source_quote(body, operation.local_run_id)
            wording = memory_fact_text(body.get('text') or '', body.get('_source'))
            by_run[operation.local_run_id].append(SourcePreference(wording, quote))
    return by_run


async def existing_proposal(db, store, user_id, run_id, text, quote, *, respect_queue):
    """Share the account lock and evidence lookup across both writers.

    The batch yields overlapping excerpts to registered after-answer commands. A worker
    checks committed rows only, so it never waits on its own pending reservation.
    """
    evidence = await source_preferences(db, user_id, [run_id], store=store,
        statuses=('candidate', 'active', 'forgotten'), pending=respect_queue)
    local = [pref for pref in evidence.get(run_id, ()) if pref.matches(text, quote)]
    if local:
        # A later, linked rejection takes priority even if its quotation had to be recovered.
        return next((pref for pref in local if pref.entry and pref.entry.status == 'forgotten'), local[0])
    # Preserve account-wide exact matching without opening bodies from other conversations.
    identifiers = [store.content_identifier(user_id, value) for value in (text, quote) if value]
    entry = await db.scalar(select(MemoryEntry).join(MemoryCandidateEvidence).where(
        MemoryEntry.user_id == user_id, MemoryCandidateEvidence.user_id == user_id,
        MemoryCandidateEvidence.content_identifier.in_(identifiers)).order_by(
            (MemoryEntry.status == 'forgotten').desc(), MemoryEntry.entry_id).limit(1))
    return SourcePreference(text, quote, entry) if entry else None


async def duplicate_candidates(db, store, entry):
    """Find earlier duplicate proposals for a rejected excerpt without touching active or unrelated entries."""
    sources = set(await db.scalars(select(MemoryCandidateEvidence.source_run_id).where(
        MemoryCandidateEvidence.user_id == entry.user_id, MemoryCandidateEvidence.entry_id == entry.entry_id,
        MemoryCandidateEvidence.source_run_id != '').distinct()))
    if not sources:
        return []
    matches = await source_preferences(db, entry.user_id, sources, store=store, statuses=('candidate', 'forgotten'))
    duplicates = {}
    for preferences in matches.values():
        rejected = next(pref for pref in preferences if pref.entry.entry_id == entry.entry_id)
        for other in preferences:
            if other.entry.status == 'candidate' and rejected.matches(other.text, other.quote):
                duplicates[other.entry.entry_id] = other.entry
    return list(duplicates.values())


async def index_memory_evidence(db, store, entry, body, *, source_run_id=None):
    """Remember content and exact quoted evidence; historical evidence survives corrections and forgetting."""
    source = body.get('source') or {}
    original = source.get('original_source')
    original = original if isinstance(original, dict) else {}
    pairs = {(source_run_id or original.get('local_run_id') or source.get('local_run_id') or '', body.get('text') or '')}
    for provenance in (source, original):
        quote = provenance.get('source_quote')
        if isinstance(quote, str) and quote.strip():
            pairs.add((source_run_id or provenance.get('local_run_id') or '', quote))
    for run_id, text in pairs:
        await db.execute(insert(MemoryCandidateEvidence).values(
            user_id=entry.user_id, entry_id=entry.entry_id, source_run_id=run_id,
            content_identifier=store.content_identifier(entry.user_id, text)).on_conflict_do_nothing())


async def index_legacy_entry(db, store, entry):
    """Build lookup metadata from the owner's existing encrypted revisions, one small page at a time."""
    last_version = 0
    while True:
        versions = list(await db.scalars(select(MemoryVersion).where(
            MemoryVersion.entry_id == entry.entry_id,
            MemoryVersion.entry_version > last_version,
        ).order_by(MemoryVersion.entry_version).limit(32)))
        if not versions:
            break
        for version in versions:
            await index_memory_evidence(db, store, entry, store.decrypt(entry.user_id, version.body))
        last_version = versions[-1].entry_version
    await index_memory_evidence(db, store, entry, store.decrypt(entry.user_id, entry.body))


async def rebuild_legacy_evidence(store):
    """Run locally with the owner's storage key during upgrade; never sends old text to the analysis model."""
    count = 0
    missing = ~exists().where(MemoryCandidateEvidence.entry_id == MemoryEntry.entry_id)
    while True:
        async with store.factory() as db, db.begin():
            entry = await db.scalar(select(MemoryEntry).where(missing).order_by(MemoryEntry.entry_id).limit(1))
            if entry is None:
                return count
            await store.lock_scope(db, entry.user_id)
            await index_legacy_entry(db, store, entry)
            count += 1


async def has_unindexed_memory(db, user_id, *, forgotten_only=False):
    """Detect incomplete upgrade metadata without opening unrelated encrypted bodies."""
    missing = select(MemoryEntry.entry_id).where(
        MemoryEntry.user_id == user_id, ~exists().where(
            MemoryCandidateEvidence.user_id == user_id, MemoryCandidateEvidence.entry_id == MemoryEntry.entry_id))
    if forgotten_only:
        missing = missing.where(MemoryEntry.status == 'forgotten')
    return await db.scalar(missing.limit(1)) is not None


async def suppressed_source_ids(db, user_id, source_run_ids):
    """Identify sources requiring a privacy check, not a reason to discard the entire turn."""
    if not source_run_ids:
        return set()
    if await has_unindexed_memory(db, user_id, forgotten_only=True):
        return set(source_run_ids)
    return set(await db.scalars(select(MemoryCandidateEvidence.source_run_id).join(
        MemoryEntry, MemoryEntry.entry_id == MemoryCandidateEvidence.entry_id
    ).where(MemoryEntry.status == 'forgotten', MemoryEntry.user_id == user_id, MemoryCandidateEvidence.user_id == user_id,
            MemoryCandidateEvidence.source_run_id.in_(source_run_ids)).distinct()))


async def visible_topic_facts(db, user_id, facts):
    """Hide only rejected clauses; use the equality index for copies attributed to other sources."""
    from assistant_api.services.memory_repository import for_session
    if not facts:
        return []
    if not await db.scalar(select(MemoryEntry.entry_id).where(
            MemoryEntry.user_id == user_id, MemoryEntry.status == 'forgotten').limit(1)):
        return facts
    if await has_unindexed_memory(db, user_id, forgotten_only=True):
        return []
    sources = [field.get('source_run_ids', [field.get('source_run_id')]) for field in facts]
    evidence = await source_preferences(db, user_id, {rid for group in sources for rid in group})
    store = for_session(db)
    identifiers = {text: store.content_identifier(user_id, text) for text in {fact['text'] for fact in facts}}
    blocked_content = set(await db.scalars(select(MemoryCandidateEvidence.content_identifier).join(
        MemoryEntry, MemoryEntry.entry_id == MemoryCandidateEvidence.entry_id
    ).where(MemoryCandidateEvidence.user_id == user_id, MemoryEntry.user_id == user_id, MemoryEntry.status == 'forgotten',
            MemoryCandidateEvidence.content_identifier.in_(identifiers.values()))))
    visible = []
    for fact, run_ids in zip(facts, sources):
        projected = PreferenceMask.for_sources(evidence, run_ids).redact(fact['text'], generated=True)
        if OMITTED in projected:
            projected = projected.replace(OMITTED, '').strip(' 。！？；，,;!？\n')
        elif identifiers[fact['text']] in blocked_content:
            continue
        if projected:
            visible.append({**fact, 'text': projected})
    return visible


async def relevant_candidates(db, store, user_id, source_runs, *, evidence=None):
    """Expose up to eight reviewable memories. Unfinished and rejected evidence is never a preference."""
    from assistant_api.services.conversation_history import public_turn, scrub
    scope = await db.get(MemoryScope, user_id, populate_existing=True)
    if scope and not scope.enabled:
        return []
    allowed_runs = [row for row in source_runs if row.user_id == user_id and public_turn(row)]
    entry_ids = {ref['entry_id'] for row in allowed_runs
                 for ref in ((row.context_json or {}).get('api_flow') or {}).get('memory_sources', [])
                 if isinstance(ref,dict) and ref.get('entry_id')}
    if evidence is None:
        evidence = await source_preferences(db, user_id, [row.local_run_id for row in allowed_runs],
            store=store, statuses=('candidate', 'active', 'forgotten'), pending=True)
    origins = {}
    known_text = {}
    for row in allowed_runs:
        for pref in evidence.get(row.local_run_id, ()):
            if pref.entry and pref.entry.status in ('candidate', 'active'):
                origins.setdefault(pref.entry.entry_id, []).append(row.local_run_id)
                known_text[pref.entry.entry_id] = pref.text
    entry_ids.update(origins)
    rows = await db.scalars(select(MemoryEntry).where(MemoryEntry.user_id == user_id,
        MemoryEntry.sensitive.is_(False), MemoryEntry.status.in_(['active','candidate']),
        MemoryEntry.entry_id.in_(entry_ids)
    ).order_by(MemoryEntry.entry_id).limit(MAX_RELATED_ENTRIES))
    related = []
    for entry in rows:
        text = known_text.get(entry.entry_id)
        if text is None:
            body = store.decrypt(user_id, entry.body)
            text = memory_fact_text(body.get('text'), body.get('source'))
        if isinstance(text, str) and text and scrub(text) == text:
            related.append({'entry_id': entry.entry_id, 'version': entry.entry_version,
                            'status': entry.status, 'text': text, 'source_run_ids': origins.get(entry.entry_id, [])})
    return related


async def apply_extracted_candidates(db, store, user_id, candidates, source_runs, *, batch_id):
    """Validate frozen user quotes, deduplicate and save candidates with receipts inside the batch transaction."""
    if not candidates:
        return []
    from assistant_api.services.conversation_history import public_turn, scrub
    scope = await store.lock_scope(db,user_id)
    if not scope.enabled:
        return []
    missing_index = await has_unindexed_memory(db, user_id)
    runs = {row.local_run_id:row for row in source_runs if row.user_id == user_id}
    applied = []
    for position, raw in enumerate(candidates):
        candidate = ExtractedCandidate.model_validate(raw)
        run = runs.get(candidate.source_run_id)
        context = (run.context_json or {}) if run else {}
        flow = context.get('api_flow') or {}
        turn = public_turn(run) if run else None
        if (not turn or turn['outcome'] != 'answer'
                or candidate.source_quote not in turn['user_message']
                or '〔已隐去凭据〕' in candidate.source_quote
                or scrub(candidate.text) != candidate.text):
            raise ForbiddenError('candidate_source_mismatch','候选需要引用本批已完成对话中的本人原话。')
        # A competing active/candidate interpretation is never overwritten by automatic extraction.
        if candidate.related_entry_ids or missing_index or declined_memory_quote(turn['user_message'], candidate.source_quote):
            continue
        provenance = {'kind':'user_message','local_run_id':run.local_run_id,'source_quote':candidate.source_quote,
                      'text_origin':'user_quote' if candidate.text == candidate.source_quote else 'model_rewrite',
                      'matter_id':flow.get('matter_id'),'proposed_by':'ai','executed_by':'assistant',
                      'intent':'incidental','batch_id':batch_id}
        fact = memory_fact_text(candidate.text, provenance)
        matched = await existing_proposal(db, store, user_id, run.local_run_id, fact,
                                          candidate.source_quote, respect_queue=True)
        if matched:
            if matched.entry:
                await index_memory_evidence(db,store,matched.entry,{'text':fact,'source':provenance})
            continue
        result = await store.mutate_in_transaction(db,user_id,{'action':'propose','text':fact,
            'key':f'memory-candidate:{batch_id}:{position}', '_source':provenance})
        applied.append({**result, 'source_run_id': run.local_run_id})
    return applied
