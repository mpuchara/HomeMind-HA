# Benchmarki

Narzędzie porównawcze repozytorium: `tools/benchmark_full_runtime_pair.py`. Do akceptacji porównać te same dane i okna pomiarowe na baseline i kandydacie. Osobno rejestrować latencję ingress/intent/ACK, Correct, tempo logiki replay i bajty zapisu. Brak nowego pomiaru wydajności i stabilności na urządzeniu dla tej zmiany.


Porównanie Windows/Python 3.11 z c69daf32 dla samej iteracji archiwum SQLite. Prywatna baza testowa, ten sam rekord i zakres po obu stronach, 6 naprzemiennych powtórzeń wariantu, porcje po maksymalnie 256 rekordów. Czasy to mediany.

| Zbiór | Przed | Po |
| --- | ---: | ---: |
| 20 000 rekordów, atrybut testowy 25 znaków | 296,4 ms | 96,9 ms |
| 5 000 rekordów, atrybut testowy 2 048 znaków | 91,7 ms | 57,7 ms |

Pomiar obejmuje iterację, bez treningu modelu, współdzielonej historii i urządzenia Raspberry Pi.
