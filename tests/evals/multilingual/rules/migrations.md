# Zasada: migracje schematu bazy danych

Migracje są wyłącznie addytywne: dodajemy kolumny i tabele, nigdy nie usuwamy ani nie zmieniamy nazw w jednym
wdrożeniu. Usunięcie kolumny wymaga dwóch wydań: najpierw kod przestaje jej używać, potem migracja ją usuwa.
