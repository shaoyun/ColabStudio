//go:build !headless

package main

import (
	"bytes"
	"image/png"
	"testing"
)

func TestTrayIconResourceIsMonochromeTemplatePNG(t *testing.T) {
	if len(trayIconPNG) == 0 {
		t.Fatal("trayIconPNG embed is empty")
	}
	img, err := png.Decode(bytes.NewReader(trayIconPNG))
	if err != nil {
		t.Fatalf("decode trayIconPNG: %v", err)
	}
	b := img.Bounds()
	if b.Dx() != 64 || b.Dy() != 64 {
		t.Fatalf("tray icon size = %dx%d, want 64x64", b.Dx(), b.Dy())
	}
	transparent := 0
	opaque := 0
	for y := b.Min.Y; y < b.Max.Y; y++ {
		for x := b.Min.X; x < b.Max.X; x++ {
			r, g, bl, a := img.At(x, y).RGBA()
			if a == 0 {
				transparent++
				continue
			}
			opaque++
			if r != 0 || g != 0 || bl != 0 {
				t.Fatalf("pixel (%d,%d) not monochrome template RGB=(%d,%d,%d), a=%d", x, y, r, g, bl, a)
			}
		}
	}
	if transparent == 0 || opaque == 0 {
		t.Fatalf("expected both transparent and opaque template pixels, transparent=%d opaque=%d", transparent, opaque)
	}
}
