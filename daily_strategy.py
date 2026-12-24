from datetime import datetime, timezone
import json
from pathlib import Path
import requests


def fetch_solar_forecast(lat: float, lon: float) -> dict:
    """Fetch a basic short-range solar radiation forecast from Open-Meteo."""
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "shortwave_radiation,cloud_cover",
        "forecast_days": 1,
    }
    response = requests.get(url, params=params, timeout=15)
    response.raise_for_status()
    return response.json()


def build_daily_strategy(sites: list[dict]) -> dict:
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sites": [],
    }

    for site in sites:
        try:
            data = fetch_solar_forecast(site["lat"], site["lon"])
            radiation = data.get("hourly", {}).get("shortwave_radiation", [])
            avg_radiation = round(sum(radiation) / len(radiation), 2) if radiation else 0.0
            mode = "charge_and_export" if avg_radiation >= 300 else "conserve_battery"
        except Exception as exc:
            avg_radiation = None
            mode = "fallback_local_schedule"
            report.setdefault("errors", []).append({site["name"]: str(exc)})

        report["sites"].append(
            {
                "name": site["name"],
                "avg_shortwave_radiation_wm2": avg_radiation,
                "recommended_mode": mode,
            }
        )

    return report


def main() -> None:
    sites = [
        {"name": "Accra-Pilot-01", "lat": 5.6037, "lon": -0.1870},
    ]
    strategy = build_daily_strategy(sites)
    output_path = Path("daily_strategy_report.json")
    output_path.write_text(json.dumps(strategy, indent=2), encoding="utf-8")
    print(f"Wrote {output_path} with {len(strategy['sites'])} site(s).")


if __name__ == "__main__":
    main()
    
