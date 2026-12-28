# City Weather MCP server

Lets Claude and other AI apps that support MCP look up the current weather in a city.
No account or API key is needed.

Try asking: *"What's the weather in Mumbai?"*

## The tool

`get_weather` takes a `city` and an optional `country` (a name such as "India" or a code such as "IN").

It returns:

- the matched city, region and country
- temperature and feels-like temperature in °C
- humidity in %
- rain and showers in mm, counted separately
- wind speed in km/h and wind direction in degrees
- the local time of the reading
- where the data came from

If Open-Meteo's forecast is unavailable, the server uses MET Norway's forecast for the current hour
instead and says so. The backup gives one precipitation figure for the hour (rain, showers and snow
together) in place of separate rain and showers.

If the city isn't found or both weather services fail, it says so. It never makes up a value.
Many places share a name, so add a country if the wrong one is matched.

## Use it online

Add this address as a custom connector in Claude, or in any app that supports remote MCP servers:

```
https://weather-mcp-dg2r.onrender.com/mcp
```

The server sleeps when nobody is using it. The first request after a break can take about a minute.

## Run it on your own computer

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/).
2. Download this repository.
3. Add this to `claude_desktop_config.json`, using your own full paths, then restart Claude Desktop:

```json
{
  "mcpServers": {
    "weather": {
      "command": "/full/path/to/uv",
      "args": ["--directory", "/full/path/to/weather-mcp", "run", "server.py"]
    }
  }
}
```

To test it, run `uv run test_server.py`.

To run the online version locally, run `uv run server.py --http`. It will be at `http://localhost:8000/mcp`.

## Privacy

The city's name and coordinates are sent to Open-Meteo to look up the weather, plus a country code if
one is recognised. If the backup is needed, only the coordinates are sent to MET Norway. Its forecasts
are kept in memory by coordinates for a few hours, as its terms require, and cleared when the server
restarts. The server never records who asked. The hosting company may keep standard connection logs.

## Limits and credit

Weather data by [Open-Meteo.com](https://open-meteo.com/), licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

The free Open-Meteo service is for [non-commercial use](https://open-meteo.com/en/terms) and has a daily
limit. Everyone using the online server shares it, so the server stops calling Open-Meteo when it gets
close.

Backup forecasts are based on data from [MET Norway](https://api.met.no/), licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), with wind speed converted to km/h. MET Norway
does not endorse this project. If you run your own copy, read its
[terms](https://api.met.no/doc/TermsOfService) and put your own contact link in `MET_HEADERS`.
