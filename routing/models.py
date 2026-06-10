from django.db import models


class FuelStation(models.Model):
    """
    A single fuel station loaded from the OPIS fuel-prices file.

    The source file has multiple rows per physical station (one per fuel
    grade / price reading). During import we collapse those down to one
    row per station, keeping the *minimum* retail price, because the goal
    is the cheapest possible fill-up.

    The source file has no coordinates, so latitude / longitude are filled
    in at load time by an offline city+state lookup (see the
    ``load_fuel_data`` management command). Stations whose city cannot be
    resolved are skipped, so every row stored here is map-ready.
    """

    opis_id = models.IntegerField(db_index=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=128, db_index=True)
    state = models.CharField(max_length=2, db_index=True)
    rack_id = models.CharField(max_length=16, blank=True)
    retail_price = models.FloatField()

    latitude = models.FloatField()
    longitude = models.FloatField()

    class Meta:
        indexes = [
            # Bounding-box pre-filtering during route matching hits lat/lng hard.
            models.Index(fields=["latitude", "longitude"]),
        ]
        ordering = ["retail_price"]

    def __str__(self):
        return f"{self.name} ({self.city}, {self.state}) @ ${self.retail_price:.3f}"
