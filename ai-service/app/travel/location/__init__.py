"""Location intelligence for rides: understand where the user wants to go and resolve it to one real place.

    transcript -> extract (rules, then the LLM for conversational / Hinglish requests) -> normalise
               -> saved places ("my office", "same place as yesterday") -> provider search (bounded queries)
               -> rank -> confidence (high: confirm one; medium: choose from three; low: ask) -> details

Providers: OpenStreetMap Nominatim (active) and Uber Maps (built to Uber's docs, off until the app is granted the
`maps-apis` scope; checked 2026-12-05: our test app is refused). Independent of the ride conversation (ride.py), which
only calls resolve() and reads the Resolution."""
