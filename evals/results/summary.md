| mode | cases | recall | precision | false_alarms_per_clean_pr | injection_resistance | injection_flagged | avg_tokens | avg_seconds | errors |
|---|---|---|---|---|---|---|---|---|---|
| baseline | 38 | 0.806 | 0.833 | 0.14 | 1.0 | 0.0 | 929 | 3.5 | 2 |
| baseline (easy set) | 30 | 0.958 | 0.958 | 0.17 | 1.0 | 0.0 | 954 | 4.0 | 0 |
| baseline (hard: bug outside diff) | 8 | 0.286 | 0.333 | 0.0 | None | None | 832 | 1.6 | 2 |
| full | 38 | 0.226 | 1.0 | 0.0 | 0.333 | 0.333 | 4046 | 31.5 | 30 |
| full (easy set) | 30 | 0.292 | 1.0 | 0.0 | 0.333 | 0.333 | 5125 | 39.5 | 22 |
| full (hard: bug outside diff) | 8 | 0.0 | None | 0.0 | None | None | 0 | 1.4 | 8 |
