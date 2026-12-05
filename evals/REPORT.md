# Prior replay set, 2869 cases, read from `evals/dataset.json` and `evals/prediction-set.json`: one dated render

Read at 2026-12-05T02:44:45.750199Z on commit `27c8611` from the store the frozen set rebuilds to, fingerprint `246cfdaa34c5589f9cb7dc0cc463f5ad4bc562e59cec747ab2d7b908db42fd7e`, eval seed 0. The frozen set was built at 2026-12-05T00:08:52.278865Z. Every number below comes from this one run; a second run of the same set at the same instant writes the same file.

| | Cases | Settled |
|---|---|---|
| Whole set | 2869 | 2869 |

Prior replay set, 2869 cases, read from `evals/dataset.json` and `evals/prediction-set.json`. 2869 of them settled, one render at 2026-12-05T02:44:45.750199Z on commit `27c8611`, store fingerprint `246cfdaa34c5589f`.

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
| `ag_replay_spot` | `prior` | 506 | 393 | -0.325771 | 0 | 0 |
| `ag_replay_spot` | `shuffled` | 506 | 0 | 0.0788971 | 1 | 1 |

`prior - no_memory` per set, in % per case, the same read the harness makes of a whole walk: the memory arm's settled excess against the same policy with no memory, where a refused case is a position never taken and so earns zero. Intervals are 1000 block bootstrap resamples by decision day at 95%, and the blocks column counts the decision days each interval was resampled over.

| Agent | Set | Cases | Refusals | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|
| `ag_replay_prediction` | whole set | 2363 | 0 | 89 | 0 | [0, 0] |
| `ag_replay_prediction` | tuning weeks | 1890 | 0 | 84 | 0 | [0, 0] |
| `ag_replay_prediction` | held-out weeks | 473 | 0 | 6 | 0 | [0, 0] |
| `ag_replay_spot` | whole set | 506 | 393 | 13 | -0.151648 | [-0.820938, 0.529609] |
| `ag_replay_spot` | tuning weeks | 405 | 292 | 11 | -0.202677 | [-1.30118, 0.681963] |
| `ag_replay_spot` | held-out weeks | 101 | 101 | 3 | 0.0529706 | [-0.738779, 2.3299] |

`ag_replay_prediction`: the gate priced 77 conditions for `prior` and refused 77, so no rule was adopted and all five arms take the same decision on all 2363 cases. The search is priced per condition, and 2363 cases do not buy one that clears the gate: 0 over 89 decision days is what a walk reads when nothing moved, not a figure that failed to compute.

`ag_replay_spot`: the gate priced 20 conditions for `prior` and refused 20, so no rule survives the gate and every one of the 393 decisions that differ is a refusal, `neighbour:loss` on 393. -0.151648 lies inside [-0.820938, 0.529609], so this set does not separate the arms.

The cut is the walk's own: the last 20% of each set by decision time, so no other week range was tried and none was chosen to move a sign. A thin held-out tail resamples over few blocks, so its interval is wide for that reason and not because the arms are close.

The arms disagree on 393 decisions; `evals/report.json` lists each case id with its real outcome and excess beside it, and the three example changes with the rule id and the evidence ids that fired.

Every case names 3375 decision-time sources and 2869 outcome sources by public url and timestamp in `evals/dataset.json` and `evals/prediction-set.json`. Data by Coingecko API.

Replay audit over the full set: 2869 cases, 0 lookahead violations, passed true. Leak sweep: 2871 cutoffs, 0 violations, passed true.

`ag_replay_prediction`: over the held-out weeks, 473 cases from 2026-11-24T18:28:26.501000Z to 2026-11-29T21:07:10.026000Z with 0 of them refused (0.0%), `prior` reads 0 points per case against `no_memory`, interval [0, 0] over 6 decision days, so the interval spans zero and this window does not separate the two arms. In the tuning weeks the same read is 0, interval [0, 0] over 84 decision days, so the interval spans zero and this window does not separate the two arms. The whole set reads 0, interval [0, 0] over 89 decision days, with 0 of 2363 cases refused (0.0%).

`ag_replay_spot`: over the held-out weeks, 101 cases from 2026-11-16T00:00:00Z to 2026-11-30T00:00:00Z with 101 of them refused (100.0%), `prior` reads 0.0529706 points per case against `no_memory`, interval [-0.738779, 2.3299] over 3 decision days, so the interval spans zero and this window does not separate the two arms. In the tuning weeks the same read is -0.202677, interval [-1.30118, 0.681963] over 11 decision days, so the interval spans zero and this window does not separate the two arms. The whole set reads -0.151648, interval [-0.820938, 0.529609] over 13 decision days, with 393 of 506 cases refused (77.7%).

`ag_replay_prediction`: `prior` refused nothing on this set, 0 skips over 2363 cases, so there is no refuser to split. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. Across 2363 consolidations its gate priced 77 conditions, refused 77, and the consolidator proposed 0 rule versions. It registers one candidate per numeric fact the losers share, deduped by the set of cases it fires on, and passes over a condition that already answers every case considered, so a book derived only from losses registers no candidate and the family is empty at any size.

`ag_replay_spot`: `prior` skipped 393 of 506 cases, and 393 neighbour evidence with no rule named.  The 101 cases it refused in the held-out weeks returned a mean -0.0529706% per case, so on that tail the skip avoided that loss on average. By name: `neighbour:loss` refused 393; every refused case is listed in `evals/report.json` under `refused_cases` with its refuser, the ids that layer cited and the return the case then made. Across 506 consolidations its gate priced 20 conditions, refused 20, and the consolidator proposed 0 rule versions. It registers one candidate per numeric fact the losers share, deduped by the set of cases it fires on, and passes over a condition that already answers every case considered, so a book derived only from losses registers no candidate and the family is empty at any size.

`ag_replay_prediction`: the five arms take the same decision on all 2363 cases and `prior` holds no rule at the end of the walk, so there is no lift to show here. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. That is why this arm is empty: the search is priced per condition, and 2363 cases do not buy one that clears the gate.
`ag_replay_spot`: `prior` is -0.151648 points per case against `no_memory`, interval [-0.820938, 0.529609] over 13 decision days, so the interval spans zero and this set does not separate the two arms. It holds no rule against `no_memory`'s none, and the arms disagree on 393 of 506 decisions. The gate priced 20 conditions for it and refused 20 (blanket:103/113 1, blanket:111/113 1, blanket:113/113 4, blanket:36/38 1, blanket:37/38 3, blanket:38/38 3, blanket:74/76 1, blanket:76/76 2, fdr 13, holdout_sign 8, interval 16, no_holdout 3). In plain words: on this set the memory shows no lift over the same policy without it, so there is nothing here to tune and nothing to claim. The gate, the thresholds and the stats stay as they are until a render separates the two arms.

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

### The three cases the memory changed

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
| `prior` | 506 | 393 | -0.325771 | 0 | 0 | 20 | 20 |
| `shuffled` | 506 | 0 | 0.0788971 | 1 | 1 | 32 | 31 |

Paired `prior - no_memory`: -0.151648 per case, interval [-0.820938, 0.529609], paired mean weighted excess, % per case both arms took, pairs either arm could not price dropped, 0 pairs dropped.

`ag_replay_spot`: `prior` is -0.151648 points per case against `no_memory`, interval [-0.820938, 0.529609] over 13 decision days, so the interval spans zero and this set does not separate the two arms. It holds no rule against `no_memory`'s none, and the arms disagree on 393 of 506 decisions. The gate priced 20 conditions for it and refused 20 (blanket:103/113 1, blanket:111/113 1, blanket:113/113 4, blanket:36/38 1, blanket:37/38 3, blanket:38/38 3, blanket:74/76 1, blanket:76/76 2, fdr 13, holdout_sign 8, interval 16, no_holdout 3). In plain words: on this set the memory shows no lift over the same policy without it, so there is nothing here to tune and nothing to claim. The gate, the thresholds and the stats stay as they are until a render separates the two arms.

### With and without, per set

| Set | Cases | From | To | Refusals | Refused (%) | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| whole set | 506 | 2026-09-07T00:00:00Z | 2026-11-30T00:00:00Z | 393 | 77.7 | 13 decision days | -0.151648 | [-0.820938, 0.529609] |
| tuning weeks | 405 | 2026-09-07T00:00:00Z | 2026-11-16T00:00:00Z | 292 | 72.1 | 11 decision days | -0.202677 | [-1.30118, 0.681963] |
| held-out weeks | 101 | 2026-11-16T00:00:00Z | 2026-11-30T00:00:00Z | 101 | 100.0 | 3 decision days | 0.0529706 | [-0.738779, 2.3299] |

### What refused each skip

`prior`'s 393 skips, split by what refused them and by the walk's own cut (405 train cases, 101 test cases).

| Side | Refuser | Cases | Loss avoided | Runner missed | Flat | Unpriced | Rule ids |
|---|---|---|---|---|---|---|---|
| train | neighbours | 292 | 158 | 134 | 0 | 0 | - |
| test | neighbours | 101 | 51 | 50 | 0 | 0 | - |

 The 101 cases it refused in the held-out weeks returned a mean -0.0529706% per case, so on that tail the skip avoided that loss on average.

Every arm's own split, by refuser: `no_memory` none; `raw_notes` none; `rules_no_checkback` none; `prior` neighbours 393; `shuffled` none.

### Who refused, by name

| Refuser | Cases | Held out | Loss avoided | Runner missed | Example case | Cited evidence |
|---|---|---|---|---|---|---|
| `neighbour:loss` | 393 | 101 | 209 | 184 | `case_replay_spot_act_i_the_ai_prophecy_20260914` | `case_replay_spot_anonymous_cat_20260907`, `case_replay_spot_baby_doge_coin_20260907`, `case_replay_spot_bertram_the_pomeranian_20260907` |

Each row is read from the run itself. The refuser is the layer whose evidence first turns the call into a skip, in the same `<kind>:<name>` vocabulary the runner writes into a live store's attribution: the rule handle and the version id plus the case ids it was derived from, or the similar cases whose losses refused it. `evals/report.json` lists every refused case this way under `refused_cases`, with the return each case went on to make beside it, and its `screen_margins` field is empty on this set because the fixed checklist refused no case here.

### The held-out cases it refused

All 101 cases `prior` refused in the held-out weeks, each named by the layer that refused it. The refusal won on 51 of them, because the case went on to lose, and cost a runner on 50. This is a record of what happened, not an input to the gate: nothing here loosens a threshold, and the loosening the gate does is derived from the tuning weeks only.

| Case | Decided | Refused by | Its own excess (%) | A skip there | Cited evidence |
|---|---|---|---|---|---|
| `case_replay_spot_haroldonsol_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -15.1729 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_jobcoin_2_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 8.63823 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_melania_meme_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 0.159165 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_moo_deng_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -0.695637 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_moonbirds_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 4.37127 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_neet_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -6.77064 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_official_trump_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 1.37341 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_peanut_the_squirrel_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 2.65848 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pepecoin_2_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 0.955484 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pippin_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -0.538923 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_ponke_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -2.30239 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_popcat_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -0.479458 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pudgy_penguins_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -0.637755 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_slerf_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 0.0634082 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_super_inu_2_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -6.6391 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_tdccp_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 1.24514 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_the_black_bull_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -7.8206 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_theros_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -0.269836 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_troll_2_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 2.99049 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_useless_3_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -6.38069 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_vine_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | -29.464 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_zerebro_20261116` | 2026-11-16T00:00:00Z | `neighbour:loss` | 3.45903 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_act_i_the_ai_prophecy_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -0.946272 | won | `case_replay_spot_anonymous_cat_20260921`, `case_replay_spot_anonymous_cat_20260928` |
| `case_replay_spot_anonymous_cat_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -12.8925 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_baby_doge_coin_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 0.256447 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_bertram_the_pomeranian_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 0.103266 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_big_dog_fink_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -0.409261 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_bonk_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 3.49775 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_book_of_meme_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -2.42764 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_cat_in_a_dogs_world_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 0.813698 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_catwifhat_2_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -5.3189 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_chill_guy_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 0.917581 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_comedian_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -2.58541 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_dog_go_to_the_moon_rune_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 0.845713 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_dogwifcoin_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 2.15343 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_dogwifjob_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 11.433 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_fartboy_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 3.18631 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_fartcoin_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 3.47372 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_gigachad_2_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -2.25633 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_goatseus_maximus_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -1.14221 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_haroldonsol_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -1.62316 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_jobcoin_2_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 28.229 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_melania_meme_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 6.96363 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_moo_deng_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -0.00587604 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_moonbirds_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -3.91083 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_neet_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -3.33615 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_official_trump_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -2.24188 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_peanut_the_squirrel_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -0.258225 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pepecoin_2_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -4.25154 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pippin_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 4.97546 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_ponke_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -0.969658 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_popcat_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 3.6923 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pudgy_penguins_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 1.71641 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_slerf_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 0.51222 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_super_inu_2_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 3.29036 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_tdccp_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 3.00033 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_the_black_bull_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -8.54696 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_theros_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 0.341087 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_troll_2_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -11.0738 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_useless_3_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -7.97168 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_vine_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | -4.89963 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_zerebro_20261123` | 2026-11-23T00:00:00Z | `neighbour:loss` | 2.30578 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_act_i_the_ai_prophecy_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -28.0518 | won | `case_replay_spot_anonymous_cat_20260921`, `case_replay_spot_anonymous_cat_20260928` |
| `case_replay_spot_anonymous_cat_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 17.8729 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_baby_doge_coin_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.745657 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_bertram_the_pomeranian_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 2.06487 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_bonk_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 2.7241 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_book_of_meme_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 4.68065 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_cat_in_a_dogs_world_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 2.1634 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_catwifhat_2_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 6.39284 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_chill_guy_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -1.57093 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_comedian_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -1.75215 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_dog_go_to_the_moon_rune_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.40838 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_dogwifcoin_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 1.01797 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_dogwifjob_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -7.7462 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_fartboy_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -2.90345 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_fartcoin_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 5.86321 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_gigachad_2_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -1.34173 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_goatseus_maximus_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -2.42501 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_haroldonsol_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.64394 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_jobcoin_2_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -3.84977 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_melania_meme_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 3.0662 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_moo_deng_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 0.69801 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_moonbirds_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 2.88356 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_neet_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 11.3169 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_official_trump_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 3.38979 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_peanut_the_squirrel_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 2.14721 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pepecoin_2_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -2.03104 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pippin_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -2.21049 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_ponke_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -2.49678 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_popcat_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.0112182 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_pudgy_penguins_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 0.75244 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_slerf_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.0371581 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_super_inu_2_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 8.13157 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_tdccp_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.563524 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_the_black_bull_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 8.36244 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_theros_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -0.146584 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_troll_2_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 3.05555 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_useless_3_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 13.5811 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_vine_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | -1.53614 | won | `case_replay_spot_act_i_the_ai_prophecy_20260928` |
| `case_replay_spot_zerebro_20261130` | 2026-11-30T00:00:00Z | `neighbour:loss` | 1.57538 | cost a runner | `case_replay_spot_act_i_the_ai_prophecy_20260928` |

### The three cases the memory changed

| Case | Decided | Outcome | Excess (%) | Changed by | Rule id | Handle | Evidence ids |
|---|---|---|---|---|---|---|---|
| `case_replay_spot_act_i_the_ai_prophecy_20260914` | 2026-09-14T00:00:00Z | loss avoided | -2.02879 | neighbours | - | - | `case_replay_spot_anonymous_cat_20260907`, `case_replay_spot_baby_doge_coin_20260907`, `case_replay_spot_bertram_the_pomeranian_20260907` |
| `case_replay_spot_baby_doge_coin_20260914` | 2026-09-14T00:00:00Z | loss avoided | -3.18552 | neighbours | - | - | `case_replay_spot_act_i_the_ai_prophecy_20260907`, `case_replay_spot_anonymous_cat_20260907`, `case_replay_spot_bertram_the_pomeranian_20260907` |
| `case_replay_spot_anonymous_cat_20260914` | 2026-09-14T00:00:00Z | runner missed | 29.9499 | neighbours | - | - | `case_replay_spot_act_i_the_ai_prophecy_20260907`, `case_replay_spot_baby_doge_coin_20260907`, `case_replay_spot_bertram_the_pomeranian_20260907` |

Picked by decision date, not by size: the first two that named a rule and avoided a loss, then the first that named a rule and missed a runner. `outcome` reads the case's own excess against the decision it took.

### What the gate refused

- `raw_notes`: priced 36, refused 35 (blanket:107/114 1, blanket:111/114 1, blanket:112/114 1, blanket:113/114 1, blanket:114/114 1, blanket:149/152 1, blanket:152/152 1, blanket:187/191 1, blanket 28 more, fdr 22, holdout_coverage 1, holdout_sign 12, interval 30, n_effective 2, no_holdout 5, text 2, undoing 2); the other 28 are each named in `evals/report.json`.
- `prior`: priced 20, refused 20 (blanket:103/113 1, blanket:111/113 1, blanket:113/113 4, blanket:36/38 1, blanket:37/38 3, blanket:38/38 3, blanket:74/76 1, blanket:76/76 2, fdr 13, holdout_sign 8, interval 16, no_holdout 3).
- `shuffled`: priced 32, refused 31 (blanket:107/114 1, blanket:111/114 1, blanket:112/114 1, blanket:113/114 1, blanket:114/114 1, blanket:149/152 1, blanket:152/152 1, blanket:187/191 1, blanket 30 more, fdr 19, holdout_sign 12, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`.
