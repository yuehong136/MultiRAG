package testsupport

// IngestionComponentNames is the exact public catalog in name order.
// Keep it independent of the runtime registry so missing or extra registrations fail tests.
func IngestionComponentNames() []string {
	return []string{
		"compiler", "extractor", "file", "grouptitlechunker", "hierarchytitlechunker",
		"knowledgecompiler", "onechunker", "parser", "presentationchunker", "qachunker",
		"tablechunker", "tagchunker", "titlechunker", "tokenchunker", "tokenizer",
	}
}
