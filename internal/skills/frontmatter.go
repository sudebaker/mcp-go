package skills

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"math"
	"strings"
	"unicode/utf8"

	"gopkg.in/yaml.v3"
)

func parseYAML(data []byte) (map[string]any, error) {
	if len(data) > maxFileBytes {
		return nil, errors.New("YAML too large")
	}
	d := yaml.NewDecoder(bytes.NewReader(data))
	var doc yaml.Node
	if err := d.Decode(&doc); err != nil {
		return nil, err
	}
	var extra yaml.Node
	if err := d.Decode(&extra); err != io.EOF {
		return nil, errors.New("YAML must contain one document")
	}
	if len(doc.Content) != 1 {
		return nil, errors.New("expected YAML object")
	}
	nodes := 0
	v, err := convert(doc.Content[0], 0, &nodes)
	if err != nil {
		return nil, err
	}
	m, ok := v.(map[string]any)
	if !ok {
		return nil, errors.New("expected YAML object")
	}
	return m, nil
}
func convert(n *yaml.Node, depth int, nodes *int) (any, error) {
	*nodes++
	if depth > 16 || *nodes > 10000 || n.Anchor != "" || n.Kind == yaml.AliasNode || n.Style&yaml.TaggedStyle != 0 {
		return nil, errors.New("YAML exceeds structural limit or contains aliases/tags")
	}
	switch n.Kind {
	case yaml.MappingNode:
		if n.Tag != "!!map" {
			return nil, errors.New("unsupported mapping tag")
		}
		m := map[string]any{}
		for i := 0; i < len(n.Content); i += 2 {
			k := n.Content[i]
			if k.Kind != yaml.ScalarNode || k.Tag != "!!str" || k.Anchor != "" || k.Style&yaml.TaggedStyle != 0 {
				return nil, errors.New("YAML keys must be untagged strings")
			}
			if _, ok := m[k.Value]; ok {
				return nil, fmt.Errorf("duplicate YAML key %q", k.Value)
			}
			v, err := convert(n.Content[i+1], depth+1, nodes)
			if err != nil {
				return nil, err
			}
			m[k.Value] = v
		}
		return m, nil
	case yaml.SequenceNode:
		if n.Tag != "!!seq" {
			return nil, errors.New("unsupported sequence tag")
		}
		a := make([]any, 0, len(n.Content))
		for _, child := range n.Content {
			v, err := convert(child, depth+1, nodes)
			if err != nil {
				return nil, err
			}
			a = append(a, v)
		}
		return a, nil
	case yaml.ScalarNode:
		switch n.Tag {
		case "!!str":
			return n.Value, nil
		case "!!null":
			return nil, nil
		case "!!bool":
			var v bool
			err := n.Decode(&v)
			return v, err
		case "!!int":
			var v int64
			if err := n.Decode(&v); err != nil {
				return nil, err
			}
			if v > 9007199254740991 || v < -9007199254740991 {
				return nil, errors.New("integer outside interoperable JSON range")
			}
			return v, nil
		case "!!float":
			var v float64
			if err := n.Decode(&v); err != nil {
				return nil, err
			}
			if math.IsNaN(v) || math.IsInf(v, 0) {
				return nil, errors.New("nonfinite YAML number")
			}
			return v, nil
		}
	}
	return nil, errors.New("YAML value is not JSON compatible")
}

func frontmatter(data []byte, name string) (map[string]any, error) {
	lines := bytes.Split(data, []byte("\n"))
	if len(lines) < 3 || !bytes.Equal(bytes.TrimSuffix(lines[0], []byte("\r")), []byte("---")) {
		return nil, errors.New("SKILL.md must start with YAML frontmatter")
	}
	end := 0
	for i := 1; i < len(lines); i++ {
		if bytes.Equal(bytes.TrimSuffix(lines[i], []byte("\r")), []byte("---")) {
			end = i
			break
		}
	}
	if end == 0 {
		return nil, errors.New("unterminated frontmatter")
	}
	m, err := parseYAML(bytes.Join(lines[1:end], []byte("\n")))
	if err != nil {
		return nil, err
	}
	if m["name"] != name {
		return nil, errors.New("frontmatter name must equal package directory")
	}
	desc, ok := m["description"].(string)
	if !ok || strings.TrimSpace(desc) == "" || utf8.RuneCountInString(desc) > 1024 {
		return nil, errors.New("invalid skill description")
	}
	for _, key := range []string{"allowed-tools", "hooks", "required_tools", "scripts"} {
		if _, ok := m[key]; ok {
			return nil, fmt.Errorf("frontmatter field %q is forbidden", key)
		}
	}
	for _, key := range []string{"license", "compatibility"} {
		if v, exists := m[key]; exists {
			str, ok := v.(string)
			if !ok || strings.TrimSpace(str) == "" || (key == "compatibility" && utf8.RuneCountInString(str) > 500) {
				return nil, fmt.Errorf("invalid %s", key)
			}
		}
	}
	if v, exists := m["metadata"]; exists {
		meta, ok := v.(map[string]any)
		if !ok {
			return nil, errors.New("metadata must be an object")
		}
		for _, v := range meta {
			if _, ok := v.(string); !ok {
				return nil, errors.New("metadata values must be strings")
			}
		}
	}
	return m, nil
}
