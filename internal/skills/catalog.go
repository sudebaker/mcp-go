// Package skills loads reviewed Agent Skills into an immutable, local-only catalog.
package skills

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/rs/zerolog/log"
	"gopkg.in/yaml.v3"
)

const (
	maxSkills        = 100
	maxFiles         = 512
	maxFileBytes     = 1 << 20
	maxSkillBytes    = 16 << 20
	maxCatalogBytes  = 32 << 20
	maxResponseBytes = 4 << 20
	cursorLifetime   = 15 * time.Minute
)

var (
	ErrInvalid = errors.New("invalid or unavailable skill URI or cursor")
	skillName  = regexp.MustCompile(`^[a-z0-9]+(?:-[a-z0-9]+)*$`)
	segment    = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
)

type Options struct {
	Root      string
	Inventory string
	PageSize  int
}

type ManifestFile struct {
	URI    string `json:"uri"`
	Digest string `json:"digest"`
	Size   int    `json:"size"`
}

type Entry struct {
	URI         string         `json:"uri"`
	Frontmatter map[string]any `json:"frontmatter"`
	Resources   []ManifestFile `json:"resources"`
}

type file struct {
	mime string
	data string
}

type Catalog struct {
	entries  []Entry
	byURI    map[string]int
	files    map[string]file
	pageSize int
	revision [32]byte
	key      [32]byte
}

type inventory struct {
	Skills []struct {
		Path          string   `yaml:"path"`
		RequiredTools []string `yaml:"required_tools"`
		Publish       bool     `yaml:"publish"`
	} `yaml:"skills"`
}

// Load never reads network or user files. Only explicitly published packages
// with all required tools in the effective toolset are included.
func Load(opts Options, tools []string) (*Catalog, error) {
	if opts.PageSize == 0 {
		opts.PageSize = 20
	}
	if opts.PageSize < 1 || opts.PageSize > maxSkills {
		return nil, fmt.Errorf("skills page_size must be 1..%d", maxSkills)
	}
	if opts.Root == "" || opts.Inventory == "" {
		return nil, errors.New("skills root_dir and catalog_file are required")
	}
	info, err := os.Lstat(opts.Root)
	if err != nil {
		return nil, fmt.Errorf("skills root: %w", err)
	}
	if !info.IsDir() || info.Mode().Perm()&0022 != 0 {
		return nil, errors.New("skills root must be a non-symlink directory, not group/world writable")
	}
	root, err := os.OpenRoot(opts.Root)
	if err != nil {
		return nil, fmt.Errorf("open skills root: %w", err)
	}
	defer root.Close()
	// The catalog file is operator-configured, not a path derived from requests.
	invRoot, err := os.OpenRoot(pathDir(opts.Inventory))
	if err != nil {
		return nil, fmt.Errorf("open inventory directory: %w", err)
	}
	defer invRoot.Close()
	b, err := readSafe(invRoot, pathBase(opts.Inventory), maxFileBytes)
	if err != nil {
		return nil, fmt.Errorf("read inventory: %w", err)
	}
	if _, err := parseYAML(b); err != nil {
		return nil, fmt.Errorf("inventory: %w", err)
	}
	var inv inventory
	d := yaml.NewDecoder(bytes.NewReader(b))
	d.KnownFields(true)
	if err := d.Decode(&inv); err != nil {
		return nil, fmt.Errorf("decode inventory: %w", err)
	}
	if len(inv.Skills) > maxSkills {
		return nil, errors.New("too many inventory entries")
	}
	active := map[string]bool{}
	for _, t := range tools {
		active[t] = true
	}
	c := &Catalog{entries: []Entry{}, byURI: map[string]int{}, files: map[string]file{}, pageSize: opts.PageSize}
	seen := map[string]bool{}
	total := 0
	for _, s := range inv.Skills {
		if !validName(s.Path) || seen[s.Path] {
			return nil, fmt.Errorf("invalid or duplicate skill path %q", s.Path)
		}
		seen[s.Path] = true
		req := map[string]bool{}
		missing := false
		for _, t := range s.RequiredTools {
			if t == "" || req[t] {
				return nil, fmt.Errorf("invalid or duplicate required tool for %s", s.Path)
			}
			req[t] = true
			if !active[t] {
				missing = true
			}
		}
		if !s.Publish {
			continue
		}
		if missing {
			log.Info().Str("skill", s.Path).Msg("Skill omitted: required tools not in active toolset")
			continue
		}
		e, size, err := c.loadPackage(root, s.Path)
		if err != nil {
			return nil, fmt.Errorf("skill %s: %w", s.Path, err)
		}
		total += size
		if total > maxCatalogBytes {
			return nil, errors.New("skills catalog too large")
		}
		c.entries = append(c.entries, e)
	}
	sort.Slice(c.entries, func(i, j int) bool { return c.entries[i].URI < c.entries[j].URI })
	for i, e := range c.entries {
		c.byURI[e.URI] = i
	}
	raw, err := json.Marshal(c.entries)
	if err != nil {
		return nil, fmt.Errorf("marshal skill revision: %w", err)
	}
	c.revision = sha256.Sum256(raw)
	if _, err := rand.Read(c.key[:]); err != nil {
		return nil, fmt.Errorf("generate cursor key: %w", err)
	}
	return c, nil
}

func validName(s string) bool { return len(s) > 0 && len(s) <= 64 && skillName.MatchString(s) }

// On Linux use nonblocking open, so a concurrently replaced FIFO cannot block
// startup. os.Root confines all opens to the chosen directory.
func readSafe(root *os.Root, name string, limit int) ([]byte, error) {
	before, err := root.Lstat(name)
	if err != nil {
		return nil, err
	}
	if !before.Mode().IsRegular() || before.Mode().Perm()&0133 != 0 || !singleLink(before) {
		return nil, fmt.Errorf("unsafe file %q", name)
	}
	if before.Size() > int64(limit) {
		return nil, errors.New("file too large")
	}
	f, err := root.OpenFile(name, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !os.SameFile(before, st) || !st.Mode().IsRegular() || !singleLink(st) || st.Mode() != before.Mode() {
		return nil, errors.New("file changed while opening")
	}
	data, err := io.ReadAll(io.LimitReader(f, int64(limit)+1))
	if err != nil {
		return nil, err
	}
	after, err := f.Stat()
	if err != nil {
		return nil, err
	}
	current, err := root.Lstat(name)
	if err != nil {
		return nil, err
	}
	if len(data) > limit || int64(len(data)) != st.Size() || st.Size() != after.Size() || st.ModTime() != after.ModTime() || before.ModTime() != st.ModTime() || !os.SameFile(after, current) || !singleLink(after) || !singleLink(current) || after.Mode() != before.Mode() || current.Mode() != before.Mode() {
		return nil, errors.New("file changed while reading or exceeds limit")
	}
	if !utf8.Valid(data) || bytes.IndexByte(data, 0) >= 0 {
		return nil, errors.New("only valid UTF-8 text without NUL is supported")
	}
	return data, nil
}
func singleLink(i fs.FileInfo) bool {
	st, ok := i.Sys().(*syscall.Stat_t)
	return ok && st.Nlink == 1
}
func pathDir(p string) string  { return path.Dir(p) }
func pathBase(p string) string { return path.Base(p) }

func (c *Catalog) loadPackage(root *os.Root, name string) (Entry, int, error) {
	info, err := root.Lstat(name)
	if err != nil || !info.IsDir() {
		return Entry{}, 0, errors.New("package must be a real directory")
	}
	e := Entry{URI: "skill://" + name + "/SKILL.md", Resources: []ManifestFile{}}
	size := 0
	dirs := 0
	err = fs.WalkDir(root.FS(), name, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel := strings.TrimPrefix(p, name+"/")
		if p != name {
			for _, part := range strings.Split(rel, "/") {
				if !segment.MatchString(part) || part == "." || part == ".." || part == "scripts" {
					return errors.New("unsafe path or scripts directory")
				}
			}
			if len(rel) > 1024 || strings.Count(rel, "/") > 12 {
				return errors.New("path too deep")
			}
		}
		if d.IsDir() {
			dirs++
			if dirs > maxFiles {
				return errors.New("too many directories")
			}
			i, err := root.Lstat(p)
			if err != nil {
				return err
			}
			if !i.IsDir() || i.Mode().Perm()&0022 != 0 {
				return errors.New("unsafe directory")
			}
			return nil
		}
		if len(e.Resources) >= maxFiles {
			return errors.New("too many files")
		}
		if path.Base(rel) == "SKILL.md" && rel != "SKILL.md" {
			return errors.New("nested skill not supported")
		}
		mime := ""
		switch strings.ToLower(path.Ext(rel)) {
		case ".md":
			mime = "text/markdown"
		case ".txt":
			mime = "text/plain"
		case ".json":
			mime = "application/json"
		case ".yaml", ".yml":
			mime = "application/yaml"
		case ".csv":
			mime = "text/csv"
		default:
			return errors.New("file type not approved for text-only catalog")
		}
		b, err := readSafe(root, p, maxFileBytes)
		if err != nil {
			return err
		}
		size += len(b)
		if size > maxSkillBytes {
			return errors.New("skill too large")
		}
		if rel == "SKILL.md" {
			fm, err := frontmatter(b, name)
			if err != nil {
				return err
			}
			e.Frontmatter = fm
		}
		uri := "skill://" + name + "/" + rel
		if _, ok := c.files[uri]; ok {
			return errors.New("duplicate file URI")
		}
		digest := sha256.Sum256(b)
		c.files[uri] = file{mime: mime, data: string(b)}
		e.Resources = append(e.Resources, ManifestFile{URI: uri, Digest: "sha256:" + hex.EncodeToString(digest[:]), Size: len(b)})
		return nil
	})
	if err != nil {
		return Entry{}, 0, err
	}
	if e.Frontmatter == nil {
		return Entry{}, 0, errors.New("missing root SKILL.md")
	}
	sort.Slice(e.Resources, func(i, j int) bool { return e.Resources[i].URI < e.Resources[j].URI })
	raw, err := json.Marshal(e)
	if err != nil || len(raw) > maxResponseBytes-4096 {
		return Entry{}, 0, errors.New("skill entry exceeds response limit")
	}
	return e, size, nil
}

func cloneEntry(e Entry) Entry {
	// JSON round trip makes nested metadata and manifest independent of snapshot.
	b, _ := json.Marshal(e)
	var out Entry
	_ = json.Unmarshal(b, &out)
	return out
}
func (c *Catalog) Len() int { return len(c.entries) }
func (c *Catalog) Get(uri string) (Entry, error) {
	i, ok := c.byURI[uri]
	if !ok {
		return Entry{}, ErrInvalid
	}
	return cloneEntry(c.entries[i]), nil
}
func (c *Catalog) Read(uri string) (mime, text string, err error) {
	f, ok := c.files[uri]
	if !ok {
		return "", "", ErrInvalid
	}
	return f.mime, f.data, nil
}

// The signed cursor is scoped to the current snapshot and authenticated
// principal. It contains only offset, expiry and MAC, never a user identifier.
func (c *Catalog) sign(data []byte, subject string) []byte {
	m := hmac.New(sha256.New, c.key[:])
	m.Write(c.revision[:])
	m.Write(data)
	m.Write([]byte(subject))
	return m.Sum(nil)
}
func (c *Catalog) cursor(offset int, subject string) string {
	data := make([]byte, 16)
	binary.BigEndian.PutUint64(data, uint64(offset))
	binary.BigEndian.PutUint64(data[8:], uint64(time.Now().Add(cursorLifetime).Unix()))
	return base64.RawURLEncoding.EncodeToString(append(data, c.sign(data, subject)...))
}
func (c *Catalog) offset(cursor, subject string) (int, error) {
	if cursor == "" {
		return 0, nil
	}
	if len(cursor) != 64 {
		return 0, ErrInvalid
	}
	b, err := base64.RawURLEncoding.DecodeString(cursor)
	if err != nil || len(b) != 48 || !hmac.Equal(b[16:], c.sign(b[:16], subject)) {
		return 0, ErrInvalid
	}
	n := binary.BigEndian.Uint64(b)
	exp := binary.BigEndian.Uint64(b[8:])
	if n == 0 || n >= uint64(len(c.entries)) || exp < uint64(time.Now().Unix()) {
		return 0, ErrInvalid
	}
	return int(n), nil
}
func (c *Catalog) List(ctx context.Context, cursor, subject string) ([]Entry, string, error) {
	start, err := c.offset(cursor, subject)
	if err != nil {
		return nil, "", err
	}
	out := []Entry{}
	size := 0
	for i := start; i < len(c.entries) && len(out) < c.pageSize; i++ {
		if err := ctx.Err(); err != nil {
			return nil, "", err
		}
		b, _ := json.Marshal(c.entries[i])
		if size+len(b)+1 > maxResponseBytes-4096 {
			break
		}
		size += len(b) + 1
		out = append(out, cloneEntry(c.entries[i]))
	}
	next := ""
	if start+len(out) < len(c.entries) {
		next = c.cursor(start+len(out), subject)
	}
	return out, next, nil
}
