# Zasada: kwoty pieniężne jako Decimal

Kwoty pieniężne przechowujemy i liczymy wyłącznie jako `Decimal` z jawną walutą. Typ `float` jest zabroniony
w obliczeniach finansowych, bo błędy zaokrągleń kumulują się przy sumowaniu.
