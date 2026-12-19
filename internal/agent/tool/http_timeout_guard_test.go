package tool

import (
	"go/ast"
	"go/parser"
	"go/token"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

func TestHTTPHelperTimeouts(t *testing.T) {
	helper := NewHTTPHelper()
	for _, client := range []*http.Client{helper.client, helper.pinnedClient(net.ParseIP("1.1.1.1"))} {
		transport, ok := client.Transport.(*http.Transport)
		if !ok || client.Timeout <= 0 || transport.DialContext == nil || transport.TLSHandshakeTimeout <= 0 || transport.IdleConnTimeout <= 0 {
			t.Fatal("expected bounded HTTP client, dialer, handshake and idle pool")
		}
	}
}

func TestToolsNoUnboundedHTTPCalls(t *testing.T) {
	files, err := filepath.Glob("*.go")
	if err != nil || len(files) == 0 {
		t.Fatalf("read tool sources: %v", err)
	}
	fset := token.NewFileSet()
	for _, path := range files {
		if strings.HasSuffix(path, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		for _, imp := range file.Imports {
			if imp.Path.Value != `"net/http"` {
				continue
			}
			name := "http"
			if imp.Name != nil {
				name = imp.Name.Name
			}
			ast.Inspect(file, func(node ast.Node) bool {
				sel, ok := node.(*ast.SelectorExpr)
				if !ok {
					return true
				}
				obj, ok := sel.X.(*ast.Ident)
				if !ok || obj.Name != name || obj.Obj != nil {
					return true
				}
				switch sel.Sel.Name {
				case "Get", "Post", "PostForm", "Head", "NewRequest", "DefaultClient":
					t.Errorf("%v: use a bounded HTTP client and request context", fset.Position(sel.Pos()))
				}
				return true
			})
		}
	}
}
