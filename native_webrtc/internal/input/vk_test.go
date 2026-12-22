package input

import "testing"

func TestResolveVK(t *testing.T) {
	cases := []struct {
		key  string
		vk   int
		want int
	}{
		{"a", 0, 65},
		{"W", 0, 87},
		{"z", 0, 90},
		{"KeyW", 0, 87},
		{"0", 0, 48},
		{"9", 0, 57},
		{"Digit4", 0, 52},
		{"f1", 0, 112},
		{"F12", 0, 123},
		{"esc", 0, 27},
		{"escape", 0, 27},
		{"space", 0, 32},
		{" ", 0, 32},
		{"enter", 0, 13},
		{"return", 0, 13},
		{"tab", 0, 9},
		{"backspace", 0, 8},
		{"shift", 0, 160},
		{"lshift", 0, 160},
		{"rshift", 0, 161},
		{"ctrl", 0, 162},
		{"lctrl", 0, 162},
		{"rctrl", 0, 163},
		{"alt", 0, 164},
		{"lalt", 0, 164},
		{"ralt", 0, 165},
		{"up", 0, 38},
		{"down", 0, 40},
		{"left", 0, 37},
		{"right", 0, 39},
		{"~", 0, 192},
		{"backquote", 0, 192},
		{"windows", 0, 91},
		{"windowsleft", 0, 91},
		{"metaleft", 0, 91},
		{"MetaLeft", 0, 91},
		{"windowsright", 0, 92},
		{"metaright", 0, 92},
		{"MetaRight", 0, 92},
		{"scrolllock", 0, 145},
		{"ScrollLock", 0, 145},
		{"87", 0, 87},
		{"0x57", 0, 87},
		{"", 160, 160},
	}
	for _, tc := range cases {
		got, err := ResolveVK(tc.key, tc.vk)
		if err != nil {
			t.Errorf("ResolveVK(%q, %d) unexpected error: %v", tc.key, tc.vk, err)
			continue
		}
		if got != tc.want {
			t.Errorf("ResolveVK(%q, %d) = %d, want %d", tc.key, tc.vk, got, tc.want)
		}
	}

	if _, err := ResolveVK("nonexistent_key_xyz", 0); err == nil {
		t.Fatal("expected error for unknown key")
	}
}
