package models

// ParseListModel enriches the provider's callable IDs in their original order.
func ParseListModel(api *APIConfig, provider string, names []string, err error) ([]ListModelResponse, error) {
	if err != nil {
		return nil, err
	}
	rows := make([]ListModelResponse, 0, len(names))
	if api == nil || api.Catalog == nil {
		for _, name := range names {
			rows = append(rows, ListModelResponse{Name: name})
		}
		return rows, nil
	}
	for _, model := range api.Catalog.DescribeSupportedModels(provider, names) {
		row := ListModelResponse{Name: model.Name, MaxTokens: model.MaxTokens, Thinking: model.Thinking, Tools: model.Tools, MaxDimension: model.MaxDimension}
		if model.ModelTypes != nil {
			row.ModelTypes = *model.ModelTypes
		}
		if model.Dimensions != nil {
			row.Dimensions = *model.Dimensions
		}
		rows = append(rows, row)
	}
	return rows, nil
}
