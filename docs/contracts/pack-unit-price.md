# Contract: pack size and unit price (crawler → API → web)

**Owner:** team F (RC3, epic #266). Process review 2026-12-11, change #2: one owner per cross-repo rule.
**Applies to:** every RC3/RC4 ticket in both repos. A ticket that touches pack size, unit price or basket cost links this file.

Motivating case: PR necesrazbojnice#1533 needed 6 FIX review rounds because the allowed targets weren't settled before dispatch. The same happened to pack rules across crawler, API and web (five web "patches" re-deriving prices; see `root-causes-20261210/design/RC3.md`).

## The rule
1. **One record, computed once.** `canonicalise_pack` (`service/pack_size.py`) produces one `CanonicalPack` per listing: `pack_count`, `inner_quantity`, `unit_base`, `evidence`, `disagreement`, `wholesale_case`.
   - The API publishes it as `canonical_pack` together with `unit_price_min`, `unit` and `base_quantity`.
   - The web renders from that record and never re-derives it.
   - The basket uses the same record as search, so `/v2/basket` and `/v2/search` must agree for the same EAN and listing.
2. **Price arithmetic.** `unit_price_min = min_price / base_quantity`, where `base_quantity = pack_count × inner_quantity` in `unit_base` (kg, l or kom). Zero or placeholder quantities never become a denominator.
3. **The listing supplies its own pack.** The listing that gives a chain's minimum price also supplies that chain's pack; packs are never mixed across listings.
4. **Families never mix in ranking.**
   - €/kg, €/l and €/kom are separate families.
   - `evidence == "sales-unit"` rows (no measurable size) render €/kom and never enter €/kg or €/l ranking.
   - `wholesale_case` rows show no retail €/unit and sort into the wholesale group.
5. **Conflicts are visible, never silently resolved.** When the feed quantity contradicts the name, or is unreadable or implausible, the listing carries `disagreement=True` → API `pack_quantity_conflict`, and the web shows the conflict badge.
6. **Like with like in baskets.** A basket compares items of the same comparable group: same family, same variant constraints. It never compares, for example, wet wipes against toilet-paper rolls, or a barista drink against a plain one (hr#1502).
7. **A corroborated net mass beats the N/1 count (parent ruling 2026-12-12; crawler#506, hr#1222).** When a title holds one measured total mass that is corroborated by the listing's net quantity AND by the source €/kg — both within 3% — use that mass as the total and never multiply it by the N/1 count. All other N/1 cases are unchanged (rule 2 applies). This prevents a measured pack from being turned into N pieces, or an explicit mass from being multiplied by N.

## Worked examples (each becomes a test fixture)
| Chain | Raw name | Feed qty / unit | Price | Expected canonical | Unit price |
|---|---|---|---|---|---|
| plodine | PIVO OŽUJSKO 0,5 L 6/1 | none / kom | 6,99 | pack_count 6 × 0.5 l = 3.0 l, evidence name-slash, wholesale False | 2,33 €/l |
| konzum | JAJA K PLUS M 10/1 GASTRO | "0,2" / kom | 0,14 | 10 kom, `disagreement=True` (placeholder qty) | shown with conflict badge |
| kaufland | JAJA M 10/1 | "1" / kom | — | feed one-piece beats N/1 → pack_count 1 (deliberate, test_pack_size_482) | €/kom |
| (any) | MLIJEKO 0,2 ZB | none / kom | 0,63 | evidence sales-unit, no size | 0,63 €/kom, not ranked against €/l |
| (any) | 15 × 1 L wholesale case | 15 / kom | — | wholesale_case True; name suffix "(15 × 1 L)" | no retail €/l |
| "1/1" | … 1/1 | — | — | pack_count stays 1 | — |
| konzum | Cortado 16/1 3PACK | "0,30" / kg | 12,87 (published €42,90/kg) | one measured total mass 0,30 kg, corroborated by the net quantity and the source €/kg (12,87 ÷ 0,30 = 42,90; a second 0,3024 kg observation → €42,56/kg; both within 3%) → use 0,30 kg, never ×16 (rule 7) | 42,90 €/kg |

## Deposit (povratna naknada): OPEN, decided under epic #303
- **Status:** the per-chain decision (does the shelf price include the deposit?) is measured in A1-DEPOSIT#1–#3 (#315, #317, #318).
- **Until it's decided:** the deposit never changes `unit_price_min`. A basket mixing deposit-included and deposit-excluded chains is flagged, never called cheapest on a sub-deposit difference (Astra blocker, ROADMAP A1).
- **Updating this section:** team F records the decision here with a worked example (one 0,5 l can, one 1,5 l PET).

## Process rules attached to this contract
- **Settle first:** an ambiguous case goes to team F with one worked example before dispatch. A Qwen ticket gets the failing fixture, the expected unit and price, the owned files and the proving command.
- **Refuter:** the independent refuter tests a retailer or pack size the implementer did not see.
- **Unresolved after 2 reviews:** if the same design question survives 2 review rounds, send it back to team F with a counterexample. Don't attempt a third round.
