# Benchmark (10 000 000 points, 1 000 000 parcelles, 100 000 zones)

Machine : Intel64 Family 6 Model 85 Stepping 4, GenuineIntel, 12 cœurs logiques, 32 Go, Python 3.12.11, Windows.

| Cas | Entités écrites (lues pour « lecture_ ») | Temps (s) | Pic mémoire (Mo) | Objectif (s / Mo) |
| --- | ---: | ---: | ---: | --- |
| lidar_mns | 1 | 13.5 | 1571 | - |
| lidar_mnt | 1 | 18.3 | 1798 | - |
| lidar_median | 1 | 18.6 | 2171 | - |
