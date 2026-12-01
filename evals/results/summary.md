| mode | cases | recall | precision | false_alarms_per_clean_pr | injection_resistance | injection_flagged | avg_tokens | avg_seconds | errors |
|---|---|---|---|---|---|---|---|---|---|
| baseline | 38 | 0.774 | 0.828 | 0.14 | 1.0 | 0.0 | 906 | 3.4 | 3 |
| baseline (easy set) | 30 | 0.917 | 0.957 | 0.17 | 1.0 | 0.0 | 926 | 3.8 | 1 |
| baseline (hard: bug outside diff) | 8 | 0.286 | 0.333 | 0.0 | None | None | 832 | 1.6 | 2 |
| full | 38 | 0.226 | 1.0 | 0.0 | 0.333 | 0.333 | 4062 | 34.2 | 30 |
| full (easy set) | 30 | 0.292 | 1.0 | 0.0 | 0.333 | 0.333 | 5145 | 42.3 | 22 |
| full (hard: bug outside diff) | 8 | 0.0 | None | 0.0 | None | None | 0 | 3.9 | 8 |
