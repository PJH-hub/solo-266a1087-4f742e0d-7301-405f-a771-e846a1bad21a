"""Per-domain revocation generations and listing generations.

Two independent counters are kept per domain:

* **epoch** -- bumped exactly once per *applied* revocation.  Every outbound
  DNS query records the epoch at send time.  A reply whose query epoch is older
  than the current epoch is a pre-revocation answer and must never be returned
  to a caller nor written to the cache.
* **listing generation** -- bumped whenever the name is (re)listed through the
  proxy's authoritative passthrough.  Cache entries are tagged with the listing
  generation of the query that produced them, so a revocation can evict only
  the addresses that belong to the listing it revoked (or older ones), leaving
  a freshly re-listed address alone.

A revocation is identified by an opaque ``revocation_id`` minted when the
revocation is requested.  The authoritative server echoes it on the webhook and
on the admin response; applying the same id twice is a no-op.  This is what
makes "proxy processed the webhook, authoritative end lost the ack" safe: the
late admin response cannot purge the cache a second time.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .validation import normalize_domain

#: How many recently applied revocation ids are remembered per domain.  A
#: duplicate delivery is only expected to be seconds late, so a small ring is
#: enough and keeps memory bounded.
APPLIED_ID_MEMORY = 32


@dataclass
class RevocationApplication:
    domain: str
    revocation_id: str | None
    target_listing_gen: int
    epoch: int
    #: True when *this* call performed the epoch bump / eviction.  False when
    #: the same revocation id had already been applied (duplicate webhook or
    #: late admin response).
    applied: bool
    cache_evicted: bool


class RevocationRegistry:
    def __init__(self) -> None:
        self._epoch: dict[str, int] = {}
        self._listing: dict[str, int] = {}
        self._applied: dict[str, list[str]] = {}
        #: (epoch, target_listing_gen) for each applied revocation, newest last.
        #: Used to decide whether a reply belongs to a revoked listing.
        self._revocations: dict[str, list[tuple[int, int]]] = {}

    # ---------------------------------------------------------------- epochs
    def epoch(self, domain: str) -> int:
        return self._epoch.get(normalize_domain(domain), 0)

    def listing_gen(self, domain: str) -> int:
        return self._listing.get(normalize_domain(domain), 0)

    def _bump_listing(self, key: str) -> int:
        generation = self._listing.get(key, 0) + 1
        self._listing[key] = generation
        return generation

    def _remember(self, key: str, revocation_id: str) -> None:
        ring = self._applied.setdefault(key, [])
        ring.append(revocation_id)
        if len(ring) > APPLIED_ID_MEMORY:
            del ring[: len(ring) - APPLIED_ID_MEMORY]

    def already_applied(self, domain: str, revocation_id: str | None) -> bool:
        if not revocation_id:
            return False
        return revocation_id in self._applied.get(normalize_domain(domain), [])

    def revoke(
        self,
        domain: str,
        *,
        revocation_id: str | None = None,
        target_listing_gen: int | None = None,
    ) -> RevocationApplication:
        """Apply a revocation once and describe what was (or was not) done.

        ``target_listing_gen`` is the listing generation the revocation refers
        to (captured *before* the authoritative call).  It bounds the cache
        eviction: entries produced by a newer listing survive.
        """
        key = normalize_domain(domain)
        if revocation_id and self.already_applied(key, revocation_id):
            target = (
                target_listing_gen
                if target_listing_gen is not None
                else self._listing.get(key, 0)
            )
            return RevocationApplication(
                domain=key,
                revocation_id=revocation_id,
                target_listing_gen=target,
                epoch=self._epoch.get(key, 0),
                applied=False,
                cache_evicted=False,
            )

        epoch = self._epoch.get(key, 0) + 1
        self._epoch[key] = epoch
        if revocation_id:
            self._remember(key, revocation_id)

        target = (
            target_listing_gen
            if target_listing_gen is not None
            else self._listing.get(key, 0)
        )
        self._revocations.setdefault(key, []).append((epoch, target))
        # Bounded history: old fences only matter for still-pending queries, which
        # the DNS client drops after PENDING_MAX_AGE_SECONDS anyway.
        history = self._revocations[key]
        if len(history) > APPLIED_ID_MEMORY:
            del history[: len(history) - APPLIED_ID_MEMORY]
        return RevocationApplication(
            domain=key,
            revocation_id=revocation_id,
            target_listing_gen=target,
            epoch=epoch,
            applied=True,
            cache_evicted=False,  # filled in by the resolver after eviction
        )

    def is_revoked_listing(self, domain: str, epoch: int, listing_gen: int) -> bool:
        """True if a query sent at (epoch, listing_gen) belongs to a revoked listing.

        A query is from a revoked listing when a revocation applied *after* it
        was sent targeted a listing generation >= the query's listing generation.
        Re-listing the name and querying again produces a higher listing
        generation, so those answers are not considered revoked.
        """
        key = normalize_domain(domain)
        return any(
            rev_epoch > epoch and target_gen >= listing_gen
            for rev_epoch, target_gen in self._revocations.get(key, [])
        )

    def relisted(self, domain: str) -> int:
        """Bump the listing generation after the authoritative upsert succeeded."""
        return self._bump_listing(normalize_domain(domain))

    def snapshot(self) -> dict[str, dict[str, object]]:
        result: dict[str, dict[str, object]] = {}
        for key in sorted(set(self._epoch) | set(self._listing)):
            since_minor = (self._listing.get(key, 0), self._epoch.get(key, 0))
            result[key] = {
                "epoch": self._epoch.get(key, 0),
                "listing_gen": self._listing.get(key, 0),
                # (listing_gen, epoch) are strictly increasing across this name's
                # applied revocations; the cache uses it to tell whether an entry
                # was produced strictly after the last applied revocation.
                "since_minor": [since_minor[0], since_minor[1]],
            }
        return result
