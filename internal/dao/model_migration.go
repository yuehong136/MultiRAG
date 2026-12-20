package dao

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/entity"
)

// The former varchar held only the primary capability. Multi-capability rows
// stored the complete declaration in extra.model_types. Validate both before
// attempting the type change, including disabled rows that could be re-enabled.
func legacyModelMask(primary, extra string) (entity.ModelType, error) {
	if n, err := strconv.Atoi(primary); err == nil && n > 0 && strconv.Itoa(n) == primary {
		// A restart after MySQL's implicit DDL commit can encounter the
		// already normalized decimal value in a still textual column.
		mask := entity.ModelType(n)
		if entity.ModelTypeFromStrings(mask.HumanReadable()) == mask {
			return mask, nil
		}
	}
	mask := entity.ModelTypeFromString(primary)
	if mask == 0 {
		return 0, fmt.Errorf("unrecognized primary capability")
	}
	var metadata struct {
		Types []string `json:"model_types"`
	}
	if extra != "" && json.Unmarshal([]byte(extra), &metadata) != nil {
		return 0, fmt.Errorf("invalid model metadata")
	}
	for _, name := range metadata.Types {
		bit := entity.ModelTypeFromString(name)
		if bit == 0 {
			return 0, fmt.Errorf("unrecognized model capability")
		}
		mask |= bit
	}
	return mask, nil
}

func migrateModelCapabilities(db *gorm.DB) error {
	model := &entity.TenantModel{}
	if !db.Migrator().HasTable(model) {
		return nil
	}
	columns, err := db.Migrator().ColumnTypes(model)
	if err != nil {
		return err
	}
	fields := "id, model_type"
	textual := false
	for _, column := range columns {
		switch column.Name() {
		case "extra":
			fields += ", extra"
		case "model_type":
			typ := strings.ToLower(column.DatabaseTypeName())
			textual = strings.Contains(typ, "char") || typ == "text"
		}
	}
	if !textual {
		return nil
	}
	return db.Transaction(func(tx *gorm.DB) error {
		if tx.Dialector.Name() == "postgres" {
			if err := tx.Exec("LOCK TABLE tenant_model IN ACCESS EXCLUSIVE MODE").Error; err != nil {
				return err
			}
		}
		var rows []struct{ ID, ModelType, Extra string }
		if err := tx.Table("tenant_model").Clauses(clause.Locking{Strength: "UPDATE"}).Select(fields).Find(&rows).Error; err != nil {
			return err
		}
		for i, row := range rows {
			mask, err := legacyModelMask(row.ModelType, row.Extra)
			if err != nil {
				return fmt.Errorf("migrate model %s: %w", row.ID, err)
			}
			rows[i].ModelType = strconv.Itoa(int(mask))
		}
		for _, row := range rows {
			if err := tx.Table("tenant_model").Where("id = ?", row.ID).UpdateColumn("model_type", row.ModelType).Error; err != nil {
				return err
			}
		}
		return tx.Migrator().AlterColumn(model, "ModelType")
	})
}
