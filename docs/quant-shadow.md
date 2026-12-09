# Quantitative shadow decisions

This entrypoint combines the two original methods with date-grouped statistical
calibration, costs and portfolio risk. It saves a research decision and never
opens a broker connection, changes an account or changes an original forecast.
It is not called during desktop startup or normal daily runs.

```sh
python -m shaq_daily_oracle.quant_shadow \
  --snapshot /absolute/path/request.json \
  --protocol research/protocols/quant_shadow.json \
  --output /absolute/path/new-shadow-decision.json
```

The snapshot envelope contains `payload` and its `sha256_payload` checksum.
The payload has `schema=1`, `session_date`, a timezone-aware `as_of_et`,
`forecasts` and `calibration_samples`. The decision must precede the exchange
opening time. Each forecast carries its original method identity, original model
profile, source result identity, evidence and completion timestamps, direction
and complete frozen risk history. Current outcomes do not belong in this input.
The tests provide a small valid example.

Training observations carry the same method/profile identity, original direction,
frozen volatility scale, matching entry-to-exit return, both entry and exit times and the first
capture time of that price version. Only earlier available labels can enter a
fit. A date receives one unit of calibration weight regardless of how many
stocks it contains. Missing or invalid inputs have explicit reasons; a failed
stock does not prevent the other stocks from being evaluated.

Output retains the original forecasts and gives three separate shadow views:
each original method and a fixed equal-method combination. Shared symbols become
one position. These are research portfolios, not new official accounts. A
forecast remains visible when the policy holds cash. The absence of a positive
estimated advantage after costs is a valid result, not a guaranteed risk-free
improvement or proof that the original direction is wrong.

Positive target weights require the optional `quant-research` dependency group.
The default desktop dependency set is unchanged. Before paper fills, use
`quant_signal.plan_integer_targets`: it checks fixed fees and rechecks portfolio
risk after missing legs and integer rounding. Target weights alone are not an
execution instruction. The estimated volatility and common-shock constraints
are model checks, not guaranteed realized drawdown limits.

All risk preferences live in the supplied research protocol, outside the formal
registered production configuration directory. Existing output files are
immutable; an identical request can be repeated, while a changed decision needs
a new path. No external data is downloaded by this command.

The decision design follows the return/risk/cost separation in
[Boyd et al. (2017)](https://web.stanford.edu/~boyd/papers/cvx_portfolio.html).
The scalar zero-prior calibration is a SHAQ research adaptation. Original model
opinions are not probabilities, and the recent record does not establish a
profitable trading strategy.

## Portable risk inference

`python -m shaq_daily_oracle.quant_risk_json --model MODEL.json --inputs INPUTS.jsonl`
evaluates a locally supplied frozen absolute-return quantile model using only the
Python standard library. Models are not downloaded or enabled automatically.
The supplied artifact binds feature order, preprocessing, float32 rounding,
continuous tree splits, fixed calibration and the training cutoff.
For a standalone run without application dependencies, use
`python -S src/shaq_daily_oracle/quant_risk_json.py --model MODEL.json --inputs INPUTS.jsonl`.
The entire model is validated once before processing inputs. Each nonblank input
line produces one result with a one-based physical `row_index` and `status`.
Successful results retain the prediction fields; invalid rows have
`status: "unavailable"` and a fixed `reason`: `invalid_encoding`, `invalid_json`,
or `invalid_input`. Other rows continue. Only string `symbol`, `request_id`,
`candidate_id` and `forecast_id` fields from the outer record are copied for
identification; raw inputs and exception details are not echoed. Invalid models
and file errors still fail the command. `--output` uses an immutable path: an
identical rerun is accepted, but a different result cannot overwrite it.

The caller must verify 60 consecutive completed exchange sessions and the exact
prior-session features specified by the model. A 20-day risk snapshot is insufficient. This lower
level function accepts those precomputed inputs and states that history was
validated by the caller; it does not independently fetch or certify the raw
history. Missing inputs are rejected. The result is an absolute open-to-close
return quantile, not an up/down probability or a maximum-drawdown guarantee.
The original account sizing is not connected to this module.
