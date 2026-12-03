# Adaptive AI 0.15.27

Trening grupuje zapisy prywatnej kopii historii do 256 stron odczytu lub 15 sekund, jeśli profil pamięci workera na to pozwala. Rozmiar grupy jest ograniczony także budżetem bajtów. Wiersze i kursor wznawiania są zatwierdzane razem. Tryb z mniejszym budżetem RAM zachowuje limit 64 stron i 5 sekund.

Prywatna kopia pomija indeksy służące wyłącznie retencji w bazie dodatku. Diagnostyka odróżnia zatwierdzone strony odczytu od liczby commitów kursora. Jeśli dane nie wystarczą do zapisania nowego modelu, raport rozróżnia brak modelu, brak doświadczeń i brak próbek benchmarku. Dodatek zachowuje zapisany model i zwalnia miejsce w kolejce dla następnego agenta.

Zaktualizuj i uruchom ponownie istniejący dodatek, zachowując jego katalog danych. Do lokalnej instalacji służy archiwum `HomeMind-HA-0.15.27-addon.zip`. Pełna kopia repozytorium jest dostępna w osobnej paczce. Po aktualizacji można wznowić trening.

Walidacja fizyczna na Raspberry Pi oraz pomiar zapisu po aktualizacji pozostają do wykonania.
