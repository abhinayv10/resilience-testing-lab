| Fault | Target | Runs: completed / aborted / unrecovered | User-facing error rate during fault (median) | p95 during fault, ms (median; baseline) | First failing request sent, s after injection (median over the runs that had one) | Abort after, s (median) | Recovery, s (median) |
|---|---|---|---|---|---|---|---|
| `packet_loss` | db | 5: 0 / 5 / 0 | 0% | 4644 (1127) | 0.9 (2 of 5) | 6.8 | 1.26 |
| `packet_loss` | broker | 5: 1 / 4 / 0 | 0% | 2993 (1171) | 4.7 (2 of 5) | 16.0 | 1.24 |
| `cpu_exhaustion` | db | 5: 1 / 4 / 0 | 0% | 3884 (1162) | n/a (0 of 5) | 24.0 | 1.47 |
| `cpu_exhaustion` | broker | 5: 5 / 0 / 0 | 0% | 1119 (1141) | n/a (0 of 5) | n/a | 0.24 |
| `connection_refused` | db | 5: 0 / 5 / 0 | 100% | 52 (298) | 0.8 (5 of 5) | 1.5 | 0.53 |
| `connection_refused` | broker | 5: 0 / 5 / 0 | 33% | 5038 (1194) | 0.8 (5 of 5) | 6.8 | 1.11 |
| `memory_exhaustion` | db | 5: 5 / 0 / 0 | 0% | 1118 (1159) | n/a (0 of 5) | n/a | 0.29 |
| `memory_exhaustion` | broker | 5: 5 / 0 / 0 | 0% | 1108 (1159) | n/a (0 of 5) | n/a | 0.39 |
| `disk_exhaustion` | webserver | 5: 5 / 0 / 0 | 10% | 1103 (1150) | 0.8 (5 of 5) | n/a | 0.64 |
