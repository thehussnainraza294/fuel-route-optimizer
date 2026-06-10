import csv

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from routing.models import FuelStation

# Canadian provinces appear in the source file but the assessment is USA-only.
CANADA_STATES = {
    "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU",
    "ON", "PE", "QC", "SK", "YT",
}


class Command(BaseCommand):
    help = (
        "Load the OPIS fuel-prices CSV into the database. Filters to US "
        "stations, keeps the minimum price per station, and geocodes each "
        "station from an offline city+state table (no API calls)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--fuel-csv",
            default=str(settings.FUEL_PRICES_CSV),
            help="Path to the fuel-prices CSV.",
        )
        parser.add_argument(
            "--cities-csv",
            default=str(settings.US_CITIES_CSV),
            help="Path to the offline US city/state -> lat,lng reference CSV.",
        )

    # ------------------------------------------------------------------ #
    def _load_city_index(self, path):
        """Build a {(CITY_UPPER, STATE_UPPER): (lat, lng)} lookup table."""
        index = {}
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                key = (row["CITY"].strip().upper(), row["STATE_CODE"].strip().upper())
                # First occurrence wins (the reference file lists the main city first).
                index.setdefault(key, (float(row["LATITUDE"]), float(row["LONGITUDE"])))
        return index

    # ------------------------------------------------------------------ #
    def handle(self, *args, **opts):
        city_index = self._load_city_index(opts["cities_csv"])
        self.stdout.write(f"Loaded {len(city_index):,} reference cities for geocoding.")

        # Collapse the file to one record per OPIS id, keeping the cheapest price.
        # best[opis_id] = dict(name, address, city, state, rack_id, price)
        best = {}
        total_rows = 0
        canada_rows = 0

        with open(opts["fuel_csv"], newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                total_rows += 1
                state = (row["State"] or "").strip().upper()
                if state in CANADA_STATES:
                    canada_rows += 1
                    continue

                price_raw = (row["Retail Price"] or "").strip()
                if not price_raw:
                    continue
                try:
                    price = float(price_raw)
                except ValueError:
                    continue

                try:
                    opis_id = int((row["OPIS Truckstop ID"] or "").strip())
                except ValueError:
                    continue

                current = best.get(opis_id)
                if current is None or price < current["price"]:
                    best[opis_id] = {
                        "name": (row["Truckstop Name"] or "").strip(),
                        "address": (row["Address"] or "").strip(),
                        "city": (row["City"] or "").strip(),
                        "state": state,
                        "rack_id": (row["Rack ID"] or "").strip(),
                        "price": price,
                    }

        self.stdout.write(
            f"Read {total_rows:,} rows ({canada_rows:,} Canadian rows skipped). "
            f"{len(best):,} unique US stations."
        )

        # Geocode and build model instances.
        objects = []
        skipped_geocode = 0
        for opis_id, rec in best.items():
            coords = city_index.get((rec["city"].upper(), rec["state"]))
            if coords is None:
                skipped_geocode += 1
                continue
            lat, lng = coords
            objects.append(
                FuelStation(
                    opis_id=opis_id,
                    name=rec["name"],
                    address=rec["address"],
                    city=rec["city"],
                    state=rec["state"],
                    rack_id=rec["rack_id"],
                    retail_price=rec["price"],
                    latitude=lat,
                    longitude=lng,
                )
            )

        with transaction.atomic():
            FuelStation.objects.all().delete()
            FuelStation.objects.bulk_create(objects, batch_size=1000)

        self.stdout.write(
            self.style.SUCCESS(
                f"Imported {len(objects):,} stations "
                f"({skipped_geocode:,} skipped: city not in reference table)."
            )
        )
