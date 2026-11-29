//go:build !headless

package main

import (
	_ "embed"

	"github.com/egoist/mygo"
)

//go:embed resources/tray-icon.png
var trayIconPNG []byte

func setupTray(w *mygo.Window) {
	releaseKeepRunning := platformKeepRunning("Colab Studio 后台服务管理与定时任务")
	statusItem := &mygo.MenuItem{
		Label:          "H3 Toybox · L4",
		KeepOpen:       true,
		Badge:          "未启动",
		BadgeShape:     mygo.BadgeShapePill,
		BadgeColor:     "#64748b",
		BadgeTextColor: "#ffffff",
		Click: func(*mygo.MenuItem, *mygo.Window) {
			go func() { _ = activeStudio.RefreshService() }()
		},
	}
	openWebItem := &mygo.MenuItem{
		Label: "打开服务网页",
		Click: func(*mygo.MenuItem, *mygo.Window) {
			go func() { _ = activeStudio.OpenToybox() }()
		},
	}
	refreshItem := &mygo.MenuItem{
		Label:    "刷新服务状态",
		KeepOpen: true,
		Click: func(*mygo.MenuItem, *mygo.Window) {
			go func() { _ = activeStudio.RefreshService() }()
		},
	}
	menu := mygo.NewMenu([]*mygo.MenuItem{
		statusItem,
		mygo.Separator(),
		{Label: "打开 Colab Studio", Click: func(*mygo.MenuItem, *mygo.Window) { w.Show(); mygo.App.Focus() }},
		openWebItem,
		refreshItem,
		mygo.Separator(),
		{Label: "退出（云端实例不会自动释放）", Click: func(*mygo.MenuItem, *mygo.Window) { mygo.App.Quit() }},
	})
	tray, e := mygo.NewTray(mygo.TrayOptions{ID: "colabstudio-manager", Icon: trayIconPNG, IconIsTemplate: true, ToolTip: "Colab Studio · 本地 Colab 服务管理", Menu: menu})
	if e != nil {
		releaseKeepRunning()
		return
	}
	updateTray := func(r ServiceRecord) {
		label, badge, bg := serviceTraySummary(r)
		statusItem.SetLabel(label)
		statusItem.SetBadge(badge)
		statusItem.SetBadgeColor(bg)
		openWebItem.SetEnabled(r.URL != "" && r.Runtime != "" && !r.StopRequested)
	}
	svc := activeStudio.services()
	updateTray(svc.get())
	trayNotify := make(chan struct{}, 1)
	quitCh := make(chan struct{})
	trayDone := make(chan struct{})
	go func() {
		defer close(trayDone)
		for {
			select {
			case <-quitCh:
				return
			case <-trayNotify:
				updateTray(svc.get())
			}
		}
	}()
	svc.setOnChange(func(ServiceRecord) {
		select {
		case trayNotify <- struct{}{}:
		default:
		}
	})
	quitting := false
	w.OnClose(func(e *mygo.CloseEvent) {
		if !quitting {
			e.PreventDefault()
			w.Hide()
		}
	})
	mygo.App.OnBeforeQuit(func(*mygo.QuitEvent) { quitting = true })
	mygo.App.OnWillQuit(func(*mygo.QuitEvent) {
		svc.setOnChange(nil)
		close(quitCh)
		<-trayDone
		releaseKeepRunning()
		svc.closeKeepAlive()
		tray.Destroy()
	})
}
