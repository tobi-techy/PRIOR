# Prior replay set, 2869 cases, read from `evals/dataset.json` and `evals/prediction-set.json`: one dated render

Read at 2026-12-12T11:28:12.008228Z on commit `854fe4b` from the store the frozen set rebuilds to, fingerprint `3aa4192f1f73eb9aa0cab32c314b5abbc89b42ab712ed8f5496d8f5f42659a73`, eval seed 0. The frozen set was built at 2026-12-05T00:08:52.278865Z. Every number below comes from this one run; a second run of the same set at the same instant writes the same file.

| | Cases | Settled |
|---|---|---|
| Whole set | 2869 | 2869 |

Prior replay set, 2869 cases, read from `evals/dataset.json` and `evals/prediction-set.json`. 2869 of them settled, one render at 2026-12-12T11:28:12.008228Z on commit `854fe4b`, store fingerprint `3aa4192f1f73eb9a`.

Public arm comparison. Excess is the harness's settled excess against the benchmark it already names (Data by Coingecko API). Rugs, scams and runners missed are counted from the frozen set's settle labels, not from a new search. An arm avoids a rug or a scam only by skipping that case. This set does not separate the arms: the gate refused the conditions it priced, and every `prior - no_memory` interval includes zero, so the lift is not a win.

| Agent | Slice | Arm | Cases | Excess vs benchmark (%) | Scams/rugs avoided | Runners missed | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| `ag_replay_prediction` | held-out weeks | `no_memory` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_prediction` | held-out weeks | `raw_notes` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_prediction` | held-out weeks | `rules_no_checkback` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_prediction` | held-out weeks | `prior` | 473 | -99.9939 | 0 | 0 | 0 | [0, 0] |
| `ag_replay_prediction` | held-out weeks | `shuffled` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `no_memory` | 101 | -0.0529706 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `raw_notes` | 101 | -0.0529706 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `rules_no_checkback` | 101 | -0.0529706 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `prior` | 101 | -0.157173 | 0 | 0 | -0.0886407 | [-0.183677, 0.0405789] |
| `ag_replay_spot` | held-out weeks | `shuffled` | 101 | -0.0529706 | 0 | 0 |  |  |

| Agent | Slice | Arm | Cases | Excess vs benchmark (%) | Scams/rugs avoided | Runners missed | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| `ag_replay_prediction` | whole set | `no_memory` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_prediction` | whole set | `raw_notes` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_prediction` | whole set | `rules_no_checkback` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_prediction` | whole set | `prior` | 2363 | -85.1978 | 0 | 0 | 0 | [0, 0] |
| `ag_replay_prediction` | whole set | `shuffled` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `no_memory` | 506 | 0.0788971 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `raw_notes` | 506 | 0.0788971 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `rules_no_checkback` | 506 | 0.0788971 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `prior` | 506 | 0.233058 | 0 | 0 | 0.139422 | [-0.00255203, 0.360838] |
| `ag_replay_spot` | whole set | `shuffled` | 506 | 0.0788971 | 0 | 0 |  |  |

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
| `ag_replay_spot` | `prior` | 506 | 32 | 0.233058 | 1 | 1 |
| `ag_replay_spot` | `shuffled` | 506 | 0 | 0.0788971 | 1 | 1 |

`prior - no_memory` per set, in % per case, the same read the harness makes of a whole walk: the memory arm's settled excess against the same policy with no memory, where a refused case is a position never taken and so earns zero. Intervals are 1000 block bootstrap resamples by decision day at 95%, and the blocks column counts the decision days each interval was resampled over.

| Agent | Set | Cases | Refusals | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|
| `ag_replay_prediction` | whole set | 2363 | 0 | 89 | 0 | [0, 0] |
| `ag_replay_prediction` | tuning weeks | 1890 | 0 | 84 | 0 | [0, 0] |
| `ag_replay_prediction` | held-out weeks | 473 | 0 | 6 | 0 | [0, 0] |
| `ag_replay_spot` | whole set | 506 | 32 | 13 | 0.139422 | [-0.00255203, 0.360838] |
| `ag_replay_spot` | tuning weeks | 405 | 22 | 11 | 0.196297 | [0.039273, 0.430427] |
| `ag_replay_spot` | held-out weeks | 101 | 10 | 3 | -0.0886407 | [-0.183677, 0.0405789] |

`ag_replay_prediction`: the gate priced 77 conditions for `prior` and refused 77, so no rule was adopted and all five arms take the same decision on all 2363 cases. The search is priced per condition, and 2363 cases do not buy one that clears the gate: 0 over 89 decision days is what a walk reads when nothing moved, not a figure that failed to compute.

`ag_replay_spot`: the gate priced 33 conditions for `prior` and refused 32, so 1 condition in 1 version is left standing at the end of the walk. 32 of 506 decisions differ between the arms, and the 32 decisions where the arms differ are all refusals, `neighbour:loss` on 32. 0.139422 lies inside [-0.00255203, 0.360838], so this set does not separate the arms.

The cut is the walk's own: the last 20% of each set by decision time, so no other week range was tried and none was chosen to move a sign. A thin held-out tail resamples over few blocks, so its interval is wide for that reason and not because the arms are close.

The arms disagree on 32 decisions; `evals/report.json` lists each case id with its real outcome and excess beside it, and the 3 worked examples it carries, each with what named it and the evidence ids that fired.

Every case names 3375 decision-time sources and 2869 outcome sources by public url and timestamp in `evals/dataset.json` and `evals/prediction-set.json`. Data by Coingecko API.

Replay audit over the full set: 2869 cases, 0 lookahead violations, passed true. Leak sweep: 2871 cutoffs, 0 violations, passed true.

`ag_replay_prediction`: over the held-out weeks, 473 cases from 2026-11-24T18:28:26.501000Z to 2026-11-29T21:07:10.026000Z with 0 of them refused (0.0%), `prior` reads 0 points per case against `no_memory`, interval [0, 0] over 6 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. In the tuning weeks the same read is 0, interval [0, 0] over 84 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. The whole set reads 0, interval [0, 0] over 89 decision days, with 0 of 2363 cases refused (0.0%).

`ag_replay_spot`: over the held-out weeks, 101 cases from 2026-11-16T00:00:00Z to 2026-11-30T00:00:00Z with 10 of them refused (9.9%), `prior` reads -0.0886407 points per case against `no_memory`, interval [-0.183677, 0.0405789] over 3 decision days, so the interval spans zero and this window does not separate the two arms. In the tuning weeks the same read is 0.196297, interval [0.039273, 0.430427] over 11 decision days, so the interval stays above zero and this window favours the memory. The whole set reads 0.139422, interval [-0.00255203, 0.360838] over 13 decision days, with 32 of 506 cases refused (6.3%).

`ag_replay_prediction`: `prior` refused nothing on this set, 0 skips over 2363 cases, so there is no refuser to split. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. Across 2363 consolidations its gate priced 77 conditions, refused 77, and the consolidator proposed 0 rule versions. It registers one candidate per numeric fact the losers share, deduped by the set of cases it fires on, and passes over a condition that already answers every case considered, so a book derived only from losses registers no candidate and the family is empty at any size.

`ag_replay_spot`: `prior` skipped 32 of 506 cases, and 32 neighbour evidence with no rule named.  The 10 cases it refused in the held-out weeks returned a mean 0.895271% per case, so on that tail the skip gave that gain up on average. By name: `neighbour:loss` refused 32; every refused case is listed in `evals/report.json` under `refused_cases` with its refuser, the ids that layer cited and the return the case then made. Across 506 consolidations its gate priced 33 conditions, refused 32, and the consolidator proposed 40 rule versions.

`ag_replay_prediction`: the five arms take the same decision on all 2363 cases and `prior` holds no rule at the end of the walk, so there is no lift to show here. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. That is why this arm is empty: the search is priced per condition, and 2363 cases do not buy one that clears the gate.
`ag_replay_spot`: `prior` is 0.139422 points per case against `no_memory`, interval [-0.00255203, 0.360838] over 13 decision days, so the interval spans zero and this set does not separate the two arms. It holds 1 condition in 1 version against `no_memory`'s none, and the arms disagree on 32 of 506 decisions. The gate priced 33 conditions for it and refused 32 (blanket:105/112 1, blanket:109/112 1, blanket:110/112 1, blanket:111/112 1, blanket:112/112 1, blanket:147/150 1, blanket:150/150 1, blanket:182/186 1, blanket 30 more, fdr 20, holdout_sign 8, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`. In plain words: on this set the memory comes out 0.139422 points per case ahead of the same policy without it, but the interval reaches zero, so the set does not separate the two arms and there is no lift here to stand on. The gate, the thresholds and the stats stay as they are until a render separates the two arms.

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
| `prior` | 506 | 32 | 0.233058 | 1 | 1 | 33 | 32 |
| `shuffled` | 506 | 0 | 0.0788971 | 1 | 1 | 32 | 31 |

Paired `prior - no_memory`: 0.139422 per case, interval [-0.00255203, 0.360838], paired mean weighted excess, % per case both arms took, pairs either arm could not price dropped, 0 pairs dropped.

`ag_replay_spot`: `prior` is 0.139422 points per case against `no_memory`, interval [-0.00255203, 0.360838] over 13 decision days, so the interval spans zero and this set does not separate the two arms. It holds 1 condition in 1 version against `no_memory`'s none, and the arms disagree on 32 of 506 decisions. The gate priced 33 conditions for it and refused 32 (blanket:105/112 1, blanket:109/112 1, blanket:110/112 1, blanket:111/112 1, blanket:112/112 1, blanket:147/150 1, blanket:150/150 1, blanket:182/186 1, blanket 30 more, fdr 20, holdout_sign 8, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`. In plain words: on this set the memory comes out 0.139422 points per case ahead of the same policy without it, but the interval reaches zero, so the set does not separate the two arms and there is no lift here to stand on. The gate, the thresholds and the stats stay as they are until a render separates the two arms.

### With and without, per set

| Set | Cases | From | To | Refusals | Refused (%) | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| whole set | 506 | 2026-09-07T00:00:00Z | 2026-11-30T00:00:00Z | 32 | 6.3 | 13 decision days | 0.139422 | [-0.00255203, 0.360838] |
| tuning weeks | 405 | 2026-09-07T00:00:00Z | 2026-11-16T00:00:00Z | 22 | 5.4 | 11 decision days | 0.196297 | [0.039273, 0.430427] |
| held-out weeks | 101 | 2026-11-16T00:00:00Z | 2026-11-30T00:00:00Z | 10 | 9.9 | 3 decision days | -0.0886407 | [-0.183677, 0.0405789] |

### What refused each skip

`prior`'s 32 skips, split by what refused them and by the walk's own cut (405 train cases, 101 test cases).

| Side | Refuser | Cases | Loss avoided | Runner missed | Flat | Unpriced | Rule ids |
|---|---|---|---|---|---|---|---|
| train | neighbours | 22 | 15 | 7 | 0 | 0 | - |
| test | neighbours | 10 | 4 | 6 | 0 | 0 | - |

 The 10 cases it refused in the held-out weeks returned a mean 0.895271% per case, so on that tail the skip gave that gain up on average.

Every arm's own split, by refuser: `no_memory` none; `raw_notes` none; `rules_no_checkback` none; `prior` neighbours 32; `shuffled` none.

### Who refused, by name

| Refuser | Cases | Held out | Loss avoided | Runner missed | Example case | Cited evidence |
|---|---|---|---|---|---|---|
| `neighbour:loss` | 32 | 10 | 19 | 13 | `case_replay_spot_pippin_20260914` | `case_replay_spot_moonbirds_20260907`, `case_replay_spot_fartboy_20260907`, `case_replay_spot_ponke_20260907` |

Each row is read from the run itself. The refuser is the layer whose evidence first turns the call into a skip, in the same `<kind>:<name>` vocabulary the runner writes into a live store's attribution: the rule handle and the version id plus the case ids it was derived from, or the similar cases whose losses refused it. `evals/report.json` lists every refused case this way under `refused_cases`, with the return each case went on to make beside it, and its `screen_margins` field is empty on this set because the fixed checklist refused no case here.

### The held-out cases it refused

All 10 cases `prior` refused in the held-out weeks, each named by the layer that refused it. The refusal won on 4 of them, because the case went on to lose, and cost a runner on 6. This is a record of what happened, not an input to the gate: nothing here loosens a threshold, and the loosening the gate does is derived from the tuning weeks only.

| Case | Decided | Refused by | Its own excess (%) | A skip there | Cited evidence |
|---|---|---|---|---|---|
| `case_replay_spot_slerf_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 0.0634082 | cost a runner | `case_replay_spot_jobcoin_2_20260907`, `case_replay_spot_catwifhat_2_20260907`, `case_replay_spot_theros_20261102` |
| `case_replay_spot_theros_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -0.269836 | won | `case_replay_spot_big_dog_fink_20260907`, `case_replay_spot_catwifhat_2_20260907`, `case_replay_spot_goatseus_maximus_20261012` |
| `case_replay_spot_troll_2_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 2.99049 | cost a runner | `case_replay_spot_bertram_the_pomeranian_20260907`, `case_replay_spot_goatseus_maximus_20261012`, `case_replay_spot_the_black_bull_20261012` |
| `case_replay_spot_haroldonsol_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -1.62316 | won | `case_replay_spot_slerf_20260928`, `case_replay_spot_slerf_20261012`, `case_replay_spot_theros_20261116` |
| `case_replay_spot_cat_in_a_dogs_world_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 2.1634 | cost a runner | `case_replay_spot_pippin_20260928`, `case_replay_spot_zerebro_20260928`, `case_replay_spot_peanut_the_squirrel_20260928` |
| `case_replay_spot_catwifhat_2_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 6.39284 | cost a runner | `case_replay_spot_fartboy_20261005`, `case_replay_spot_slerf_20260928`, `case_replay_spot_haroldonsol_20261005` |
| `case_replay_spot_chill_guy_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -1.57093 | won | `case_replay_spot_pippin_20260928`, `case_replay_spot_vine_20260928`, `case_replay_spot_goatseus_maximus_20260928` |
| `case_replay_spot_haroldonsol_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.64394 | won | `case_replay_spot_slerf_20261005`, `case_replay_spot_slerf_20261012`, `case_replay_spot_catwifhat_2_20261012` |
| `case_replay_spot_moo_deng_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 0.69801 | cost a runner | `case_replay_spot_goatseus_maximus_20260928`, `case_replay_spot_peanut_the_squirrel_20260928`, `case_replay_spot_book_of_meme_20260928` |
| `case_replay_spot_pudgy_penguins_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 0.75244 | cost a runner | `case_replay_spot_bonk_20260928`, `case_replay_spot_dogwifcoin_20261005`, `case_replay_spot_bonk_20261005` |

### The 3 cases the memory changed

| Case | Decided | Outcome | Excess (%) | Changed by | Rule id | Handle | Evidence ids |
|---|---|---|---|---|---|---|---|
| `case_replay_spot_pippin_20260914` | 2026-09-14T00:00:00Z | loss avoided | -1.44221 | neighbours | - | - | `case_replay_spot_moonbirds_20260907`, `case_replay_spot_fartboy_20260907`, `case_replay_spot_ponke_20260907` |
| `case_replay_spot_anonymous_cat_20260921` | 2026-09-21T00:00:00Z | loss avoided | -16.1984 | neighbours | - | - | `case_replay_spot_troll_2_20260907`, `case_replay_spot_moonbirds_20260914` |
| `case_replay_spot_baby_doge_coin_20261019` | 2026-10-19T00:00:00Z | runner missed | 0.632069 | neighbours | - | - | `case_replay_spot_anonymous_cat_20261012`, `case_replay_spot_book_of_meme_20260928`, `case_replay_spot_peanut_the_squirrel_20260928` |

Picked by decision date, not by size: the first two that named a rule and avoided a loss, then the first that named a rule and missed a runner. `outcome` reads the case's own excess against the decision it took.

### What the gate refused

- `raw_notes`: priced 36, refused 35 (blanket:107/114 1, blanket:111/114 1, blanket:112/114 1, blanket:113/114 1, blanket:114/114 1, blanket:149/152 1, blanket:152/152 1, blanket:187/191 1, blanket 28 more, fdr 22, holdout_coverage 1, holdout_sign 12, interval 30, n_effective 2, no_holdout 5, text 2, undoing 2); the other 28 are each named in `evals/report.json`.
- `prior`: priced 33, refused 32 (blanket:105/112 1, blanket:109/112 1, blanket:110/112 1, blanket:111/112 1, blanket:112/112 1, blanket:147/150 1, blanket:150/150 1, blanket:182/186 1, blanket 30 more, fdr 20, holdout_sign 8, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`.
- `shuffled`: priced 32, refused 31 (blanket:107/114 1, blanket:111/114 1, blanket:112/114 1, blanket:113/114 1, blanket:114/114 1, blanket:149/152 1, blanket:152/152 1, blanket:187/191 1, blanket 30 more, fdr 19, holdout_sign 12, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`.
