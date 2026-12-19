package service

import (
	"context"
	"encoding/json"
	"errors"
	"net/url"
	"strings"

	"multirag/internal/common"
)

const (
	boxOAuthAuthorizeURL = "https://account.box.com/api/oauth2/authorize"
	boxOAuthTokenURL     = "https://api.box.com/oauth2/token"
)

type StartBoxWebOAuthRequest struct {
	ClientID     string `json:"client_id"`
	ClientSecret string `json:"client_secret"`
	RedirectURI  string `json:"redirect_uri,omitempty"`
}

type StartBoxWebOAuthResponse struct {
	FlowID           string `json:"flow_id"`
	AuthorizationURL string `json:"authorization_url"`
	ExpiresIn        int64  `json:"expires_in"`
}

type PollBoxWebOAuthResultRequest struct {
	FlowID string `json:"flow_id"`
}

type boxWebOAuthCredentials struct {
	ClientID     string `json:"client_id"`
	ClientSecret string `json:"client_secret"`
	AccessToken  string `json:"access_token"`
	RefreshToken string `json:"refresh_token"`
}

type PollBoxWebOAuthResultResponse struct {
	Credentials boxWebOAuthCredentials `json:"credentials"`
}

func (s *ConnectorService) StartBoxWebOAuth(ctx context.Context, userID string, req *StartBoxWebOAuthRequest) (*StartBoxWebOAuthResponse, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, errConnectorOAuthForbidden
	}
	if req == nil || strings.TrimSpace(req.ClientID) == "" || strings.TrimSpace(req.ClientSecret) == "" || strings.ContainsAny(req.ClientID+req.ClientSecret, "\r\n") {
		return nil, common.CodeArgumentError, errors.New("Box client credentials are required")
	}
	oauth := s.connectorOAuth()
	redirect, origin, err := oauth.destination("box")
	if err != nil || oauth.store == nil || ctx.Err() != nil {
		return nil, common.CodeServerError, errConnectorOAuthUnavailable
	}
	if req.RedirectURI != "" && req.RedirectURI != redirect {
		return nil, common.CodeArgumentError, errors.New("redirect_uri must match the server callback")
	}
	flowID, err := connectorOAuthRandom()
	if err != nil {
		return nil, common.CodeServerError, err
	}
	client := connectorOAuthClient{ClientID: strings.TrimSpace(req.ClientID), ClientSecret: strings.TrimSpace(req.ClientSecret)}
	state := connectorOAuthAttempt{UserID: userID, Source: "box", Client: client, RedirectURI: redirect, PopupOrigin: origin}
	raw, err := json.Marshal(state)
	if err != nil {
		return nil, common.CodeServerError, errConnectorOAuthUnavailable
	}
	if ok, err := oauth.store.SetNX(ctx, ConnectorOAuthStateKey("box", flowID), string(raw), connectorOAuthTTL); err != nil || !ok {
		return nil, common.CodeServerError, errConnectorOAuthUnavailable
	}
	query := url.Values{"client_id": {client.ClientID}, "redirect_uri": {redirect}, "response_type": {"code"}, "state": {flowID}}
	return &StartBoxWebOAuthResponse{FlowID: flowID, AuthorizationURL: boxOAuthAuthorizeURL + "?" + query.Encode(), ExpiresIn: int64(connectorOAuthTTL.Seconds())}, common.CodeSuccess, nil
}

func (s *ConnectorService) BoxWebOAuthCallback(ctx context.Context, state, oauthError, code string) string {
	return s.connectorOAuth().webOAuthCallback(ctx, "box", state, oauthError, code)
}

func (s *ConnectorOAuthService) exchangeBoxAuthorizationCode(ctx context.Context, client connectorOAuthClient, code string) (string, error) {
	form := url.Values{"grant_type": {"authorization_code"}, "code": {code}, "client_id": {client.ClientID}, "client_secret": {client.ClientSecret}}
	data, err := s.exchangeToken(ctx, boxOAuthTokenURL, form)
	if err != nil {
		return "", err
	}
	access, err := connectorOAuthString(data, "access_token", true)
	if err != nil || strings.ContainsAny(access, "\r\n") {
		return "", errConnectorOAuthProtocol
	}
	refresh, err := connectorOAuthString(data, "refresh_token", true)
	if err != nil || strings.ContainsAny(refresh, "\r\n") {
		return "", errConnectorOAuthProtocol
	}
	raw, err := json.Marshal(boxWebOAuthCredentials{ClientID: client.ClientID, ClientSecret: client.ClientSecret, AccessToken: access, RefreshToken: refresh})
	return string(raw), err
}

func (s *ConnectorService) PollBoxWebOAuthResult(ctx context.Context, userID string, req *PollBoxWebOAuthResultRequest) (*PollBoxWebOAuthResultResponse, common.ErrorCode, error) {
	if req == nil {
		return nil, common.CodeArgumentError, errors.New("flow_id is required")
	}
	raw, code, err := s.connectorOAuth().pollWebOAuthResult(ctx, userID, "box", req.FlowID, "")
	if err != nil {
		return nil, code, err
	}
	var credentials boxWebOAuthCredentials
	if json.Unmarshal([]byte(raw), &credentials) != nil || credentials.ClientID == "" || credentials.ClientSecret == "" || credentials.AccessToken == "" || credentials.RefreshToken == "" {
		return nil, common.CodeServerError, errConnectorOAuthUnavailable
	}
	return &PollBoxWebOAuthResultResponse{Credentials: credentials}, common.CodeSuccess, nil
}
