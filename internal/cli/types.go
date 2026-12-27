//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package cli

// Command represents a parsed command from the CLI
type Command struct {
	Type   string
	Params map[string]interface{}
}

// Token types for the lexer
const (
	// Keywords
	TokenLogin = iota
	TokenLogout
	TokenRegister
	TokenList
	TokenServices
	TokenShow
	TokenCreate
	TokenService
	TokenShutdown
	TokenRestart
	TokenUsers
	TokenDrop
	TokenUser
	TokenAlter
	TokenActive
	TokenAdmin
	TokenAdd
	TokenDelete
	TokenPassword
	TokenDataset
	TokenDatasets
	TokenChunkStore
	TokenStore
	TokenCache
	TokenEngine
	TokenBucket
	TokenObjects
	TokenIn
	TokenOf
	TokenAgents
	TokenAgent
	TokenMemory
	TokenMemories
	TokenRole
	TokenRoles
	TokenDescription
	TokenGrant
	TokenRevoke
	TokenAll
	TokenPermission
	TokenTo
	TokenFrom
	TokenFor
	TokenResources
	TokenOn
	TokenSet
	TokenUnset
	TokenReset
	TokenVersion
	TokenVar
	TokenVars
	TokenConfigs
	TokenEnvs
	TokenKey
	TokenKeys
	TokenToken
	TokenTokens
	TokenGenerate
	TokenAvailable
	TokenSupported
	TokenModel
	TokenModels
	TokenProvider
	TokenProviders
	TokenDefault
	TokenChats
	TokenChat
	TokenOpenaiChat
	TokenStream
	TokenFiles
	TokenAs
	TokenParse
	TokenImport
	TokenInto
	TokenWith
	TokenSearch
	TokenSearches
	TokenCurrent
	TokenLLM
	TokenVLM
	TokenEmbedding
	TokenReranker
	TokenASR
	TokenTTS
	TokenAsync
	TokenSync
	TokenBenchmark
	TokenPing
	TokenIndex
	TokenVector
	TokenSize
	TokenDocMeta
	TokenName // For ALTER PROVIDER <name> NAME <new_name>
	TokenBalance
	TokenInstance
	TokenInstances
	TokenDisable
	TokenEnable
	TokenUse
	TokenCheck
	TokenThink
	TokenEffort
	TokenVerbosity
	TokenNone
	TokenMinimal
	TokenLow
	TokenMedium
	TokenHigh
	TokenMax
	TokenInsert
	TokenFile
	TokenMetadata
	TokenTable
	TokenGet
	TokenDocParse
	TokenUpdate
	TokenRemove
	TokenChunk
	TokenChunks
	TokenDocument
	TokenDocuments
	TokenTag
	TokenOCR
	TokenRegion
	TokenTask
	TokenTasks
	TokenURL
	TokenMessage
	TokenImage
	TokenVideo
	TokenAudio
	TokenLicense
	TokenFingerprint
	TokenMQ
	TokenPending
	TokenPublish
	TokenPull
	TokenNoACK
	TokenIngestors
	TokenStart
	TokenIngestor
	TokenLog
	TokenLogs
	TokenLevel
	TokenDebug
	TokenInfo
	TokenWarn
	TokenError
	TokenFatal
	TokenEmbed
	TokenText
	TokenQuery
	TokenTop
	TokenDimension
	TokenFormat
	TokenParam
	TokenPlay
	TokenSave
	TokenPanic
	TokenServer
	TokenAPI
	TokenLive
	TokenHealth
	TokenHost
	TokenConfig
	TokenRetrieve
	TokenInactive
	TokenAnalyze
	TokenSummary
	TokenStats
	TokenStorage
	TokenQuota
	TokenTree
	TokenOrphan
	TokenDays
	TokenHour
	TokenDay
	TokenMonth
	TokenWindow
	TokenActivity
	TokenData
	TokenPurge
	TokenPlan
	TokenPreview
	TokenIngestion
	TokenStop
	TokenExplain

	// Literals
	TokenIdentifier
	TokenQuotedString
	TokenNumber
	TokenFloat

	// Special
	TokenSemicolon
	TokenComma
	TokenLBracket
	TokenRBracket
	TokenEOF
	TokenIllegal
)

// Token represents a lexical token
type Token struct {
	Type  int
	Value string
}

// NewCommand creates a new command with the given type
func NewCommand(cmdType string) *Command {
	return &Command{
		Type:   cmdType,
		Params: make(map[string]interface{}),
	}
}
