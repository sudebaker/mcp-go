package skills

import (
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func write(t *testing.T, p string, b []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(p), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, b, 0644); err != nil {
		t.Fatal(err)
	}
}
func packageFile(t *testing.T, root, name string, extra string) []byte {
	t.Helper()
	b := []byte("---\nname: " + name + "\ndescription: A local workflow\nmetadata:\n  version: \"1\"\n" + extra + "---\n# Workflow\n")
	write(t, filepath.Join(root, name, "SKILL.md"), b)
	return b
}
func fixture(t *testing.T) (Options, []byte) {
	t.Helper()
	root := t.TempDir()
	b := packageFile(t, root, "alpha", "custom:\n  count: 7\n  tags: [one, two]\n")
	packageFile(t, root, "beta", "")
	write(t, filepath.Join(root, "alpha", "references", "notes.md"), []byte("line\r\nEspaña\n"))
	inv := filepath.Join(t.TempDir(), "skills.yaml")
	write(t, inv, []byte("skills:\n  - path: alpha\n    required_tools: [kb_search]\n    publish: true\n  - path: beta\n    publish: true\n"))
	return Options{Root: root, Inventory: inv, PageSize: 1}, b
}
func TestCatalogSnapshotPaginationAndIsolation(t *testing.T) {
	opts, raw := fixture(t)
	c, err := Load(opts, []string{"kb_search"})
	if err != nil {
		t.Fatal(err)
	}
	a, cur, err := c.List(context.Background(), "", "alice")
	if err != nil || len(a) != 1 || cur == "" {
		t.Fatalf("first page %v %q %v", a, cur, err)
	}
	if a[0].URI != "skill://alpha/SKILL.md" || len(a[0].Resources) != 2 {
		t.Fatal(a)
	}
	want := fmt.Sprintf("sha256:%x", sha256.Sum256(raw))
	if a[0].Resources[0].Digest != want || a[0].Resources[0].Size != len(raw) {
		t.Fatal(a)
	}
	// Defensive copy and immutable bytes after the file on disk changes.
	a[0].Frontmatter["name"] = "changed"
	a[0].Frontmatter["custom"].(map[string]any)["count"] = 42
	write(t, filepath.Join(opts.Root, "alpha", "SKILL.md"), []byte("changed"))
	e, err := c.Get("skill://alpha/SKILL.md")
	if err != nil || e.Frontmatter["name"] != "alpha" || e.Frontmatter["custom"].(map[string]any)["count"] != float64(7) {
		t.Fatal(e, err)
	}
	mime, body, err := c.Read(e.URI)
	if err != nil || mime != "text/markdown" || body != string(raw) {
		t.Fatal("snapshot changed")
	}
	_, ref, err := c.Read("skill://alpha/references/notes.md")
	if err != nil || ref != "line\r\nEspaña\n" {
		t.Fatal("reference changed")
	}
	b, next, err := c.List(context.Background(), cur, "alice")
	if err != nil || len(b) != 1 || next != "" || b[0].URI != "skill://beta/SKILL.md" {
		t.Fatal(b, next, err)
	}
	for _, tc := range []struct{ cursor, user string }{{cur, "bob"}, {cur + "X", "alice"}, {"1", "alice"}, {strings.Repeat("Z", 64), "alice"}} {
		if _, _, err := c.List(context.Background(), tc.cursor, tc.user); err == nil {
			t.Fatal("invalid cursor accepted")
		}
	}
	for _, uri := range []string{"skill://alpha/../beta/SKILL.md", "skill://alpha/%53KILL.md", "skill://alpha/SKILL.md?x=1", "skill://alpha/SKILL.md#x", "file:///etc/passwd", "skill://alpha"} {
		if _, _, err := c.Read(uri); err == nil {
			t.Fatalf("unexpected URI accepted: %s", uri)
		}
	}
}
func TestCatalogEffectiveToolset(t *testing.T) {
	opts, _ := fixture(t)
	c, err := Load(opts, nil)
	if err != nil || c.Len() != 1 {
		t.Fatal(c, err)
	}
	if _, err := c.Get("skill://alpha/SKILL.md"); err == nil {
		t.Fatal("hidden skill retrieved")
	}
	if _, _, err := c.Read("skill://alpha/references/notes.md"); err == nil {
		t.Fatal("hidden asset retrieved")
	}
}
func TestCatalogRejectsUnsafePackages(t *testing.T) {
	tests := map[string]func(*testing.T, Options){
		"symlink": func(t *testing.T, o Options) {
			if err := os.Symlink("/etc/passwd", filepath.Join(o.Root, "alpha", "leak.txt")); err != nil {
				t.Fatal(err)
			}
		},
		"hardlink": func(t *testing.T, o Options) {
			if err := os.Link(filepath.Join(o.Root, "alpha", "SKILL.md"), filepath.Join(o.Root, "alpha", "copy.md")); err != nil {
				t.Fatal(err)
			}
		},
		"script": func(t *testing.T, o Options) {
			write(t, filepath.Join(o.Root, "alpha", "scripts", "run.txt"), []byte("x"))
		},
		"executable": func(t *testing.T, o Options) {
			if err := os.Chmod(filepath.Join(o.Root, "alpha", "SKILL.md"), 0755); err != nil {
				t.Fatal(err)
			}
		},
		"nested": func(t *testing.T, o Options) {
			write(t, filepath.Join(o.Root, "alpha", "nested", "SKILL.md"), []byte("x"))
		},
		"duplicate yaml": func(t *testing.T, o Options) { packageFile(t, o.Root, "alpha", "name: alpha\n") },
		"alias": func(t *testing.T, o Options) {
			packageFile(t, o.Root, "alpha", "custom: &anchor [one]\nother: *anchor\n")
		},
		"tag":                func(t *testing.T, o Options) { packageFile(t, o.Root, "alpha", "custom: !custom value\n") },
		"script frontmatter": func(t *testing.T, o Options) { packageFile(t, o.Root, "alpha", "allowed-tools: Bash\n") },
		"invalid UTF-8":      func(t *testing.T, o Options) { write(t, filepath.Join(o.Root, "alpha", "bad.txt"), []byte{0xff}) },
		"missing manifest": func(t *testing.T, o Options) {
			if err := os.Remove(filepath.Join(o.Root, "alpha", "SKILL.md")); err != nil {
				t.Fatal(err)
			}
		},
		"oversize": func(t *testing.T, o Options) {
			write(t, filepath.Join(o.Root, "alpha", "large.txt"), make([]byte, maxFileBytes+1))
		},
		"unknown inventory field": func(t *testing.T, o Options) {
			write(t, o.Inventory, []byte("skills:\n - path: alpha\n   publish: true\n   typo: true\n"))
		},
	}
	for name, mutate := range tests {
		t.Run(name, func(t *testing.T) {
			o, _ := fixture(t)
			mutate(t, o)
			if _, err := Load(o, []string{"kb_search"}); err == nil {
				t.Fatal("unsafe package accepted")
			}
		})
	}
}
func TestApprovedExample(t *testing.T) {
	c, err := Load(Options{Root: "../../skills", Inventory: "../../configs/skills.yaml"}, []string{"kb_search", "generate_report"})
	if err != nil || c.Len() != 1 {
		t.Fatal(c, err)
	}
	e, err := c.Get("skill://investigar-kb/SKILL.md")
	if err != nil || len(e.Resources) != 2 {
		t.Fatal(e, err)
	}
	for _, f := range e.Resources {
		_, body, err := c.Read(f.URI)
		if err != nil || len(body) != f.Size || fmt.Sprintf("sha256:%x", sha256.Sum256([]byte(body))) != f.Digest {
			t.Fatal(f, err)
		}
	}
}
