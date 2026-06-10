from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    """Validates the incoming start / finish locations."""

    start = serializers.CharField(
        help_text="Start location. 'City, ST' (e.g. 'New York, NY') or 'lat,lng'."
    )
    finish = serializers.CharField(
        help_text="Finish location. 'City, ST' (e.g. 'Los Angeles, CA') or 'lat,lng'."
    )


class FuelStopSerializer(serializers.Serializer):
    station_name = serializers.CharField()
    address = serializers.CharField()
    city = serializers.CharField()
    state = serializers.CharField()
    opis_id = serializers.IntegerField()
    latitude = serializers.FloatField()
    longitude = serializers.FloatField()
    price_per_gallon = serializers.FloatField()
    miles_from_start = serializers.FloatField()
    miles_off_route = serializers.FloatField()
    gallons_purchased = serializers.FloatField()
    cost_at_stop = serializers.FloatField()
