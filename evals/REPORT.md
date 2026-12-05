# Prior replay set, 2869 cases, read from `evals/dataset.json` and `evals/prediction-set.json`: one dated render

Read at 2026-12-05T09:50:23.158960Z on commit `84545bc` from the store the frozen set rebuilds to, fingerprint `246cfdaa34c5589f9cb7dc0cc463f5ad4bc562e59cec747ab2d7b908db42fd7e`, eval seed 0. The frozen set was built at 2026-12-05T00:08:52.278865Z. Every number below comes from this one run; a second run of the same set at the same instant writes the same file.

| | Cases | Settled |
|---|---|---|
| Whole set | 2869 | 2869 |

Prior replay set, 2869 cases, read from `evals/dataset.json` and `evals/prediction-set.json`. 2869 of them settled, one render at 2026-12-05T09:50:23.158960Z on commit `84545bc`, store fingerprint `246cfdaa34c5589f`.

| Agent | Arm | Cases | Skips | Mean excess when proceed (%) | Rules active | Rule versions |
|---|---|---|---|---|---|---|
| `ag_replay_prediction` | `no_memory` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `raw_notes` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `rules_no_checkback` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `prior` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `shuffled` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_spot` | `no_memory` | 506 | 0 | 0.0788971 | 0 | 0 |
| `ag_replay_spot` | `raw_notes` | 506 | 0 | 0.0788971 | 1 | 1 |
| `ag_replay_spot` | `rules_no_checkback` | 506 | 0 | 0.0788971 | 0 | 0 |
| `ag_replay_spot` | `prior` | 506 | 1 | 0.0830708 | 1 | 1 |
| `ag_replay_spot` | `shuffled` | 506 | 0 | 0.0788971 | 1 | 1 |

`prior - no_memory` per set, in % per case, the same read the harness makes of a whole walk: the memory arm's settled excess against the same policy with no memory, where a refused case is a position never taken and so earns zero. Intervals are 1000 block bootstrap resamples by decision day at 95%, and the blocks column counts the decision days each interval was resampled over.

| Agent | Set | Cases | Refusals | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|
| `ag_replay_prediction` | whole set | 2363 | 0 | 89 | 0 | [0, 0] |
| `ag_replay_prediction` | tuning weeks | 1890 | 0 | 84 | 0 | [0, 0] |
| `ag_replay_prediction` | held-out weeks | 473 | 0 | 6 | 0 | [0, 0] |
| `ag_replay_spot` | whole set | 506 | 1 | 13 | 0.00400947 | [0, 0.0121243] |
| `ag_replay_spot` | tuning weeks | 405 | 1 | 11 | 0.00500937 | [0, 0.0157291] |
| `ag_replay_spot` | held-out weeks | 101 | 0 | 3 | 0 | [0, 0] |

`ag_replay_prediction`: the gate priced 77 conditions for `prior` and refused 77, so no rule was adopted and all five arms take the same decision on all 2363 cases. The search is priced per condition, and 2363 cases do not buy one that clears the gate: 0 over 89 decision days is what a walk reads when nothing moved, not a figure that failed to compute.

`ag_replay_spot`: the gate priced 32 conditions for `prior` and refused 31, so 1 condition in 1 version is left standing at the end of the walk. 1 of 506 decisions differs between the arms, and the 1 decision where the arms differ is a refusal, `neighbour:loss` on 1. 0.00400947 lies inside [0, 0.0121243], so this set does not separate the arms.

The cut is the walk's own: the last 20% of each set by decision time, so no other week range was tried and none was chosen to move a sign. A thin held-out tail resamples over few blocks, so its interval is wide for that reason and not because the arms are close.

The arms disagree on 1 decision; `evals/report.json` lists each case id with its real outcome and excess beside it, and the 1 worked example it carries, with what named it and the evidence ids that fired.

Every case names 3375 decision-time sources and 2869 outcome sources by public url and timestamp in `evals/dataset.json` and `evals/prediction-set.json`. Data by Coingecko API.

Replay audit over the full set: 2869 cases, 0 lookahead violations, passed true. Leak sweep: 2871 cutoffs, 0 violations, passed true.

`ag_replay_prediction`: over the held-out weeks, 473 cases from 2026-11-24T18:28:26.501000Z to 2026-11-29T21:07:10.026000Z with 0 of them refused (0.0%), `prior` reads 0 points per case against `no_memory`, interval [0, 0] over 6 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. In the tuning weeks the same read is 0, interval [0, 0] over 84 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. The whole set reads 0, interval [0, 0] over 89 decision days, with 0 of 2363 cases refused (0.0%).

`ag_replay_spot`: over the held-out weeks, 101 cases from 2026-11-16T00:00:00Z to 2026-11-30T00:00:00Z with 0 of them refused (0.0%), `prior` reads 0 points per case against `no_memory`, interval [0, 0] over 3 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. In the tuning weeks the same read is 0.00500937, interval [0, 0.0157291] over 11 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. The whole set reads 0.00400947, interval [0, 0.0121243] over 13 decision days, with 1 of 506 cases refused (0.2%).

`ag_replay_prediction`: `prior` refused nothing on this set, 0 skips over 2363 cases, so there is no refuser to split. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. Across 2363 consolidations its gate priced 77 conditions, refused 77, and the consolidator proposed 0 rule versions. It registers one candidate per numeric fact the losers share, deduped by the set of cases it fires on, and passes over a condition that already answers every case considered, so a book derived only from losses registers no candidate and the family is empty at any size.

`ag_replay_spot`: `prior` skipped 1 of 506 cases, and 1 neighbour evidence with no rule named.  By name: `neighbour:loss` refused 1; every refused case is listed in `evals/report.json` under `refused_cases` with its refuser, the ids that layer cited and the return the case then made. Across 506 consolidations its gate priced 32 conditions, refused 31, and the consolidator proposed 40 rule versions.

`ag_replay_prediction`: the five arms take the same decision on all 2363 cases and `prior` holds no rule at the end of the walk, so there is no lift to show here. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. That is why this arm is empty: the search is priced per condition, and 2363 cases do not buy one that clears the gate.
`ag_replay_spot`: `prior` is 0.00400947 points per case against `no_memory`, interval [0, 0.0121243] over 13 decision days, so the interval reaches zero at its lower end and this set does not separate the two arms. It holds 1 condition in 1 version against `no_memory`'s none, and the arms disagree on 1 of 506 decisions. The gate priced 32 conditions for it and refused 31 (blanket:106/113 1, blanket:110/113 1, blanket:111/113 1, blanket:112/113 1, blanket:113/113 1, blanket:148/151 1, blanket:151/151 1, blanket:186/190 1, blanket 30 more, fdr 19, holdout_sign 11, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`. In plain words: on this set the memory comes out 0.00400947 points per case ahead of the same policy without it, but the interval reaches zero, so the set does not separate the two arms and there is no lift here to stand on. The gate, the thresholds and the stats stay as they are until a render separates the two arms.

## `ag_replay_prediction`

Train 1890 cases decided 2026-08-31T03:40:02.433000Z through 2026-11-24T18:28:26.422000Z. Test 473 cases decided 2026-11-24T18:28:26.501000Z through 2026-11-29T21:07:10.026000Z: the last 20% of the set by decision time, which is how the walk holds out.

| Arm | Cases | Skips | Mean excess when proceed (%) | Rules active | Rule versions | Conditions priced | Refused |
|---|---|---|---|---|---|---|---|
| `no_memory` | 2363 | 0 | -85.1978 | 0 | 0 | 0 | 0 |
| `raw_notes` | 2363 | 0 | -85.1978 | 0 | 0 | 78 | 78 |
| `rules_no_checkback` | 2363 | 0 | -85.1978 | 0 | 0 | 0 | 0 |
| `prior` | 2363 | 0 | -85.1978 | 0 | 0 | 77 | 77 |
| `shuffled` | 2363 | 0 | -85.1978 | 0 | 0 | 77 | 77 |

Paired `prior - no_memory`: 0 per case, interval [0, 0], paired mean weighted excess, % per case both arms took, pairs either arm could not price dropped, 0 pairs dropped.

`ag_replay_prediction`: the five arms take the same decision on all 2363 cases and `prior` holds no rule at the end of the walk, so there is no lift to show here. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. That is why this arm is empty: the search is priced per condition, and 2363 cases do not buy one that clears the gate.

### With and without, per set

| Set | Cases | From | To | Refusals | Refused (%) | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| whole set | 2363 | 2026-08-31T03:40:02.433000Z | 2026-11-29T21:07:10.026000Z | 0 | 0.0 | 89 decision days | 0 | [0, 0] |
| tuning weeks | 1890 | 2026-08-31T03:40:02.433000Z | 2026-11-24T18:28:26.422000Z | 0 | 0.0 | 84 decision days | 0 | [0, 0] |
| held-out weeks | 473 | 2026-11-24T18:28:26.501000Z | 2026-11-29T21:07:10.026000Z | 0 | 0.0 | 6 decision days | 0 | [0, 0] |

### What refused each skip

`prior`'s 0 skips, split by what refused them and by the walk's own cut (1890 train cases, 473 test cases).

| Side | Refuser | Cases | Loss avoided | Runner missed | Flat | Unpriced | Rule ids |
|---|---|---|---|---|---|---|---|
| - | - | 0 | 0 | 0 | 0 | 0 | - |

Every arm's own split, by refuser: `no_memory` none; `raw_notes` none; `rules_no_checkback` none; `prior` none; `shuffled` none.

### Who refused, by name

No case was refused on this set, so no refusal carries a name.

### The held-out cases it refused

No held-out case was refused on this set, so no skip there is priced here.

### The cases the memory changed

No case in this set changed the call: no rule was in force on any decision here, so the three examples this report asks for do not exist for `ag_replay_prediction`. The refusals below are what the search produced instead.

### What the gate refused

- `raw_notes`: priced 78, refused 78 (blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket:1017/1021 1, blanket 959 more, fdr 67, holdout_sign 11, interval 76, n_effective 7, undoing 13); the other 959 are each named in `evals/report.json`.
- `prior`: priced 77, refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`.
- `shuffled`: priced 77, refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`.

## `ag_replay_spot`

Train 405 cases decided 2026-09-07T00:00:00Z through 2026-11-16T00:00:00Z. Test 101 cases decided 2026-11-16T00:00:00Z through 2026-11-30T00:00:00Z: the last 20% of the set by decision time, which is how the walk holds out. The cut falls between two cases decided at the same instant, 2026-11-16T00:00:00Z.

| Arm | Cases | Skips | Mean excess when proceed (%) | Rules active | Rule versions | Conditions priced | Refused |
|---|---|---|---|---|---|---|---|
| `no_memory` | 506 | 0 | 0.0788971 | 0 | 0 | 0 | 0 |
| `raw_notes` | 506 | 0 | 0.0788971 | 1 | 1 | 36 | 35 |
| `rules_no_checkback` | 506 | 0 | 0.0788971 | 0 | 0 | 0 | 0 |
| `prior` | 506 | 1 | 0.0830708 | 1 | 1 | 32 | 31 |
| `shuffled` | 506 | 0 | 0.0788971 | 1 | 1 | 32 | 31 |

Paired `prior - no_memory`: 0.00400947 per case, interval [0, 0.0121243], paired mean weighted excess, % per case both arms took, pairs either arm could not price dropped, 0 pairs dropped.

`ag_replay_spot`: `prior` is 0.00400947 points per case against `no_memory`, interval [0, 0.0121243] over 13 decision days, so the interval reaches zero at its lower end and this set does not separate the two arms. It holds 1 condition in 1 version against `no_memory`'s none, and the arms disagree on 1 of 506 decisions. The gate priced 32 conditions for it and refused 31 (blanket:106/113 1, blanket:110/113 1, blanket:111/113 1, blanket:112/113 1, blanket:113/113 1, blanket:148/151 1, blanket:151/151 1, blanket:186/190 1, blanket 30 more, fdr 19, holdout_sign 11, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`. In plain words: on this set the memory comes out 0.00400947 points per case ahead of the same policy without it, but the interval reaches zero, so the set does not separate the two arms and there is no lift here to stand on. The gate, the thresholds and the stats stay as they are until a render separates the two arms.

### With and without, per set

| Set | Cases | From | To | Refusals | Refused (%) | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| whole set | 506 | 2026-09-07T00:00:00Z | 2026-11-30T00:00:00Z | 1 | 0.2 | 13 decision days | 0.00400947 | [0, 0.0121243] |
| tuning weeks | 405 | 2026-09-07T00:00:00Z | 2026-11-16T00:00:00Z | 1 | 0.2 | 11 decision days | 0.00500937 | [0, 0.0157291] |
| held-out weeks | 101 | 2026-11-16T00:00:00Z | 2026-11-30T00:00:00Z | 0 | 0.0 | 3 decision days | 0 | [0, 0] |

### What refused each skip

`prior`'s 1 skips, split by what refused them and by the walk's own cut (405 train cases, 101 test cases).

| Side | Refuser | Cases | Loss avoided | Runner missed | Flat | Unpriced | Rule ids |
|---|---|---|---|---|---|---|---|
| train | neighbours | 1 | 1 | 0 | 0 | 0 | - |

Every arm's own split, by refuser: `no_memory` none; `raw_notes` none; `rules_no_checkback` none; `prior` neighbours 1; `shuffled` none.

### Who refused, by name

| Refuser | Cases | Held out | Loss avoided | Runner missed | Example case | Cited evidence |
|---|---|---|---|---|---|---|
| `neighbour:loss` | 1 | 0 | 1 | 0 | `case_replay_spot_act_i_the_ai_prophecy_20260914` | `case_replay_spot_anonymous_cat_20260907`, `case_replay_spot_baby_doge_coin_20260907`, `case_replay_spot_bertram_the_pomeranian_20260907` |

Each row is read from the run itself. The refuser is the layer whose evidence first turns the call into a skip, in the same `<kind>:<name>` vocabulary the runner writes into a live store's attribution: the rule handle and the version id plus the case ids it was derived from, or the similar cases whose losses refused it. `evals/report.json` lists every refused case this way under `refused_cases`, with the return each case went on to make beside it, and its `screen_margins` field is empty on this set because the fixed checklist refused no case here.

### The held-out cases it refused

No held-out case was refused on this set, so no skip there is priced here.

### The case the memory changed

| Case | Decided | Outcome | Excess (%) | Changed by | Rule id | Handle | Evidence ids |
|---|---|---|---|---|---|---|---|
| `case_replay_spot_act_i_the_ai_prophecy_20260914` | 2026-09-14T00:00:00Z | loss avoided | -2.02879 | neighbours | - | - | `case_replay_spot_anonymous_cat_20260907`, `case_replay_spot_baby_doge_coin_20260907`, `case_replay_spot_bertram_the_pomeranian_20260907` |

This set changed 1 decision, so the table is the whole of it rather than a pick of three: by decision date, and short of the three this report asks for because the memory moved no more. `outcome` reads the case's own excess against the decision it took.

### What the gate refused

- `raw_notes`: priced 36, refused 35 (blanket:107/114 1, blanket:111/114 1, blanket:112/114 1, blanket:113/114 1, blanket:114/114 1, blanket:149/152 1, blanket:152/152 1, blanket:187/191 1, blanket 28 more, fdr 22, holdout_coverage 1, holdout_sign 12, interval 30, n_effective 2, no_holdout 5, text 2, undoing 2); the other 28 are each named in `evals/report.json`.
- `prior`: priced 32, refused 31 (blanket:106/113 1, blanket:110/113 1, blanket:111/113 1, blanket:112/113 1, blanket:113/113 1, blanket:148/151 1, blanket:151/151 1, blanket:186/190 1, blanket 30 more, fdr 19, holdout_sign 11, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`.
- `shuffled`: priced 32, refused 31 (blanket:107/114 1, blanket:111/114 1, blanket:112/114 1, blanket:113/114 1, blanket:114/114 1, blanket:149/152 1, blanket:152/152 1, blanket:187/191 1, blanket 30 more, fdr 19, holdout_sign 12, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`.
