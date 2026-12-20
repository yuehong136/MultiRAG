// Package core test setup: import pregel to trigger pregel.init() which sets
// types.PregelRunFunc, ensuring compiled.Invoke() uses the Pregel execution
// engine instead of the (now removed) sequential inline fallback.
package core

import _ "multirag/internal/harness/graph/pregel"
