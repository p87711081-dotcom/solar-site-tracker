from datetime import datetime, timezone
import json
from pathlib import Path
import requests


def fetch_solar_forecast(lat: float, lon: float) -> dict:
  """Fetch a 24-hour hourly solar radiation forecast from Open-Meteo."""
  url = "https://api.open-meteo.com/v1/forecast"
  params = {
      "latitude": lat,
      "longitude": lon,
      "hourly": "shortwave_radiation,cloud_cover",
      "forecast_days": 1,
      "timezone": "GMT",
  }
  response = requests.get(url, params=params, timeout=15)
  response.raise_for_status()
  return response.json()


def build_hourly_plan(site: dict, radiation: list[float]) -> dict:
  """Build a 24-hour look-ahead dispatch plan using tariffs, diesel cost, and battery limits."""
  solar_kwp = site["solar_kwp"]
  battery_kwh = site["battery_kwh"]
  min_soc_kwh = battery_kwh * site.get("min_soc_pct", 0.20)
  max_soc_kwh = battery_kwh * site.get("max_soc_pct", 0.95)
  soc_kwh = battery_kwh * site.get("starting_soc_pct", 0.50)

  ecg_offpeak = site["ecg_offpeak_usd_per_kwh"]
  ecg_peak = site["ecg_peak_usd_per_kwh"]
  diesel_cost = site["diesel_usd_per_kwh"]
  peak_hours = set(
      site.get("peak_hours", [18, 19, 20, 21])
  )  # 6:00 PM - 9:59 PM
  load_kw_profile = site["hourly_load_kw"]

  hourly_schedule = []
  baseline_cost = 0.0
  optimized_cost = 0.0

  for hour in range(24):
    rad_wm2 = radiation[hour] if hour < len(radiation) else 0.0
    # Estimate AC solar output (assume ~78% system efficiency / derate)
    solar_kw = round(solar_kwp * (rad_wm2 / 1000.0) * 0.78, 2)
    load_kw = load_kw_profile[hour]
    is_peak = hour in peak_hours
    grid_rate = ecg_peak if is_peak else ecg_offpeak

    # Baseline (unoptimized): solar covers what it can; grid covers rest during day,
    # and expensive peak/diesel covers evening shortfall.
    net_after_solar = max(0.0, load_kw - solar_kw)
    baseline_hour_rate = diesel_cost if is_peak else grid_rate
    baseline_cost += net_after_solar * baseline_hour_rate

    # Look-ahead: check if peak evening hours are still coming today
    peak_ahead = any(h > hour and h in peak_hours for h in range(24))

    # Optimized dispatch
    surplus_solar = max(0.0, solar_kw - load_kw)
    deficit = max(0.0, load_kw - solar_kw)
    action = "solar_only"
    grid_used_kw = 0.0
    diesel_used_kw = 0.0
    battery_delta_kwh = 0.0

    if surplus_solar > 0:
      # Rule 1: Soak up free solar into the battery
      room_in_battery = max(0.0, max_soc_kwh - soc_kwh)
      charged = min(surplus_solar, room_in_battery)
      soc_kwh += charged
      battery_delta_kwh = round(charged, 2)
      action = "charge_from_solar"
    elif deficit > 0:
      available_battery = max(0.0, soc_kwh - min_soc_kwh)

      if is_peak:
        # Rule 2: Peak hours — discharge battery first to avoid peak ECG / diesel
        discharged = min(deficit, available_battery)
        soc_kwh -= discharged
        battery_delta_kwh = -round(discharged, 2)
        remaining = deficit - discharged

        if remaining > 0:
          # Use ECG grid before diesel (diesel is last resort)
          grid_used_kw = round(remaining, 2)
          action = "discharge_battery_and_grid"
        else:
          action = "discharge_battery_peak_shave"
      elif peak_ahead:
        # Rule 3 (Look-ahead): Off-peak before evening peak — SAVE battery!
        grid_used_kw = round(deficit, 2)
        action = "hold_battery_use_grid"
      else:
        # After peak hours (late night/early morning):
        # Allow battery to drop slightly so morning solar has room to charge
        target_overnight_floor = battery_kwh * 0.30
        usable_overnight = max(0.0, soc_kwh - target_overnight_floor)
        discharged = min(deficit, usable_overnight)
        soc_kwh -= discharged
        battery_delta_kwh = -round(discharged, 2)
        remaining = deficit - discharged
        grid_used_kw = round(remaining, 2)
        action = "gentle_discharge_and_grid"

    optimized_cost += (grid_used_kw * grid_rate) + (
        diesel_used_kw * diesel_cost
    )

    hourly_schedule.append({
        "hour": f"{hour:02d}:00",
        "solar_kw": solar_kw,
        "load_kw": load_kw,
        "action": action,
        "battery_soc_pct": round((soc_kwh / battery_kwh) * 100, 1),
        "battery_delta_kwh": battery_delta_kwh,
        "grid_used_kw": grid_used_kw,
    })

  daily_savings = round(baseline_cost - optimized_cost, 2)
  return {
      "avg_shortwave_radiation_wm2": (
          round(sum(radiation) / len(radiation), 2) if radiation else 0.0
      ),
      "baseline_cost_usd": round(baseline_cost, 2),
      "optimized_cost_usd": round(optimized_cost, 2),
      "estimated_daily_savings_usd": daily_savings,
      "estimated_weekly_savings_usd": round(daily_savings * 7, 2),
      "hourly_plan": hourly_schedule,
      "whatsapp_summary": (
          f"*{site['name']} — Daily 6:00 AM Dispatch Plan*\n"
          f"• *Morning/Afternoon (07:00–17:59):* Run on solar & charge battery to 95%. Hold charge for evening peak.\n"
          f"• *Peak Evening (18:00–21:59):* Discharge battery first to cut peak ECG/diesel spend.\n"
          f"• *Overnight (22:00–06:59):* Use ECG grid; let battery rest down to ~30% so morning sun has room.\n"
          f"• *Est. Savings Today:* ${daily_savings:.2f}"
      ),
  }


def build_daily_strategy(sites: list[dict]) -> dict:
  report = {
      "generated_at": datetime.now(timezone.utc).isoformat(),
      "sites": [],
  }

  for site in sites:
    try:
      data = fetch_solar_forecast(site["lat"], site["lon"])
      radiation = data.get("hourly", {}).get("shortwave_radiation", [])
      plan = build_hourly_plan(site, radiation)
      report["sites"].append({"name": site["name"], **plan})
    except Exception as exc:
      report.setdefault("errors", []).append({site["name"]: str(exc)})
      report["sites"].append({
          "name": site["name"],
          "status": "fallback_local_schedule",
      })

  return report


def main() -> None:
  # Add as many clients as you want to this list
  sites = [
      {
          "name": "Accra-Pilot-01",
          "lat": 5.6037,
          "lon": -0.1870,
          "solar_kwp": 100.0,
          "battery_kwh": 200.0,
          "min_soc_pct": 0.20,
          "max_soc_pct": 0.95,
          "starting_soc_pct": 0.50,
          "ecg_offpeak_usd_per_kwh": 0.16,
          "ecg_peak_usd_per_kwh": 0.26,
          "diesel_usd_per_kwh": 0.42,
          "peak_hours": [18, 19, 20, 21],
          # 24-hour typical C&I load profile (kW) from 00:00 to 23:00
          "hourly_load_kw": [
              18,
              16,
              15,
              15,
              18,
              25,
              38,
              52,
              60,
              65,
              68,
              70,
              68,
              66,
              64,
              60,
              55,
              62,
              72,
              68,
              54,
              40,
              28,
              22,
          ],
      },
      # Example second site (uncomment when you land Client #2):
      # {
      #     "name": "Tema-ColdStore-02",
      #     "lat": 5.6698,
      #     "lon": 0.0166,
      #     "solar_kwp": 150.0,
      #     "battery_kwh": 300.0,
      #     "ecg_offpeak_usd_per_kwh": 0.16,
      #     "ecg_peak_usd_per_kwh": 0.26,
      #     "diesel_usd_per_kwh": 0.42,
      #     "peak_hours": [18, 19, 20, 21],
      #     "hourly_load_kw": [45]*24,
      # },
  ]

  strategy = build_daily_strategy(sites)
  output_path = Path("daily_strategy_report.json")
  output_path.write_text(json.dumps(strategy, indent=2), encoding="utf-8")
  print(f"Wrote {output_path} with {len(strategy['sites'])} site(s).")


if __name__ == "__main__":
  main()
  
    
