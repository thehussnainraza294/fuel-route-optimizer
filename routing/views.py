from django.conf import settings
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from routing import services
from routing.serializers import RouteRequestSerializer


@api_view(["GET", "POST"])
def fuel_route(request):
    """
    Plan a fuel-optimized route between two US locations.

    Request (POST body or GET query params):
        start  : "City, ST" or "lat,lng"
        finish : "City, ST" or "lat,lng"

    Response includes resolved endpoints, total road distance, the
    optimized cheapest fuel stops, the total fuel cost for the trip
    (10 mpg), and a GeoJSON LineString for drawing the route map.

    Exactly one call is made to the external routing API per request; the
    start/finish geocoding and all station matching are done offline.
    """
    data = request.data if request.method == "POST" else request.query_params
    req = RouteRequestSerializer(data=data)
    req.is_valid(raise_exception=True)
    start_text = req.validated_data["start"]
    finish_text = req.validated_data["finish"]

    # 1. Resolve endpoints offline (no API call).
    try:
        start_ll = services.geocode(start_text)
        finish_ll = services.geocode(finish_text)
    except services.GeocodeError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    # 2. The single external call: fetch the road route.
    try:
        route = services.fetch_route(start_ll, finish_ll)
    except services.RoutingError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

    # 3. Match stations to the route corridor and optimize fuel stops (offline).
    #    Start with a tight corridor; widen it only if a sparse stretch would
    #    otherwise strand the vehicle. Still zero extra API calls.
    base = settings.STATION_CORRIDOR_MILES
    plan = None
    last_err = None
    for corridor in (base, base * 3, base * 6, base * 12):
        try:
            near = services.stations_along_route(route, corridor_miles=corridor)
            plan = services.optimize_fuel_stops(route, near)
            break
        except services.OptimizationError as exc:
            last_err = exc
    if plan is None:
        return Response(
            {"error": str(last_err), "total_distance_miles": round(route.total_miles, 1)},
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    # 4. Shape the response.
    stops_out = []
    for stop in plan.stops:
        sor = stop.station_on_route
        st = sor.station
        stops_out.append(
            {
                "station_name": st.name,
                "address": st.address,
                "city": st.city,
                "state": st.state,
                "opis_id": st.opis_id,
                "latitude": st.latitude,
                "longitude": st.longitude,
                "price_per_gallon": round(st.retail_price, 4),
                "miles_from_start": round(sor.position_miles, 1),
                "miles_off_route": round(sor.offset_miles, 2),
                "gallons_purchased": round(stop.gallons, 2),
                "cost_at_stop": round(stop.cost, 2),
            }
        )

    geojson = {
        "type": "Feature",
        "properties": {"summary": "driving route"},
        "geometry": {
            "type": "LineString",
            "coordinates": [[lng, lat] for (lat, lng) in route.coordinates],
        },
    }

    return Response(
        {
            "start": {"query": start_text, "latitude": start_ll[0], "longitude": start_ll[1]},
            "finish": {"query": finish_text, "latitude": finish_ll[0], "longitude": finish_ll[1]},
            "total_distance_miles": round(route.total_miles, 1),
            "estimated_duration_hours": round(route.duration_hours, 2),
            "vehicle": {
                "range_miles": settings.VEHICLE_RANGE_MILES,
                "mpg": settings.VEHICLE_MPG,
            },
            "total_fuel_cost": plan.total_cost,
            "total_gallons": plan.total_gallons,
            "fuel_stop_count": len(stops_out),
            "fuel_stops": stops_out,
            "route": geojson,
        }
    )


from django.shortcuts import render  # noqa: E402


def map_page(request):
    """Serve the interactive Leaflet map that consumes the fuel-route API."""
    return render(request, "routing/map.html")
