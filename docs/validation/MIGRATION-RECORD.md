# Migration rehearsal record

Rehearsal of the quiesced cutover (§3) and both rollback regimes (§4)
against a representative disposable V2 fixture. **No live Ninox state
was read or copied.** Timings are wall-clock on this host and are a
lower bound for the live journal (the fixture is small); the live
duration must be re-measured on the live-state copy before cutover is
authorized.

- host toolchain: python 3.14.10
- fixture final journal seq: 15
- snapshot: `v2-snapshot.tar.gz` sha256 `8f531f54a12e56a7e73be6c0ae26847fa5557d578ad4c25e9393a7769170e67c`
- fence token: `0535e180840207d2` (schema target 3)

## Timed steps

| step | ms |
|---|---:|
| build V2 fixture | 99.2 |
| quiesce (pause admission) | 7.1 |
| reconcile intents | 4.6 |
| fence writer | 0.1 |
| snapshot + checksum | 17.3 |
| migrate on copy (v2-compat -> declared pack) | 16.3 |
| verify (replay equivalence + doctor) | 15.6 |
| resume V3 (re-mint lease) | 33.1 |
| pre-production rollback (restore snapshot, unfence) | 16.5 |
| post-production rollback (archive V3, restore V2) | 30.1 |
| **total** | **239.9** |

## Outcomes

- fixture derived state: {"facts": 0, "knowledge": ["ckpt-ck1", "k1", "note-n1"], "seq": 15, "tickets": {"T1": ["done", "aaa111", false], "T2": ["review_ready", "bbb222", false], "T3": ["proposed", "", false]}}
- reconcile: busy=[] pending=[] expired=[] quarantined=[]
- fence token=0535e180840207d2 final_seq=15
- snapshot v2-snapshot.tar.gz sha256=8f531f54a12e56a7e73be6c0ae26847fa5557d578ad4c25e9393a7769170e67c seq=16
- replay-equivalence V2->V3: PASS (seq 15->16, tickets unchanged=True)
- V3 resumed: T9 claimed epoch 1
- pre-prod rollback: V2 replay restored=PASS
- post-prod rollback: V3 stream archived seq=20 sha256=12bbc132c5244785d42d7325e22c7a4718eb02f07cffb21be994d5b9b7eae1bd; V2 restored=PASS

## Verdict

- Replay-equivalence V2->V3 on the fixture: PASS.
- Pre-production rollback: PASS.
- Post-production rollback (archive + restore): PASS.

No destructive step was taken against live state. Production cutover
still requires maintainer approval (migration-validation §1 item 5).
