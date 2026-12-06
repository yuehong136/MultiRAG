# Go Canvas audio synthesis

Message uses the current Canvas actor and the configured audio dispatcher.
`gtts` and an empty model hint use the actor's authorized default model when
synthesis is requested. Explicit selection accepts a registered ID, a numeric
tenant binding, or a `name@instance@provider` reference. The dispatcher forwards
voice, language and cancellation to the Go model service. The selected driver
determines the actual audio format.

An unavailable model, malformed response, or empty audio returns an error.
Explicit-model results may be cached using the actor, selector, voice,
language and text. The cache preserves the media type. Default-model requests
go through model selection on each call. The optional
`MULTIRAG_TTS_CACHE_TTL_SECONDS` setting overrides the seven-day cache lifetime.
