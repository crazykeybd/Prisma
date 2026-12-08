"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("prismaConnector", {
  getState: () => ipcRenderer.invoke("connector:state"),
  newProfile: () => ipcRenderer.invoke("connector:new-profile"),
  saveProfile: (payload) => ipcRenderer.invoke("connector:save-profile", payload),
  deleteProfile: (profileId) =>
    ipcRenderer.invoke("connector:delete-profile", profileId),
  choosePrivateKey: () => ipcRenderer.invoke("connector:choose-private-key"),
  connect: (payload) => ipcRenderer.invoke("connector:connect", payload),
  test: (payload) => ipcRenderer.invoke("connector:test", payload),
  disconnect: () => ipcRenderer.invoke("connector:disconnect"),
  openRemote: () => ipcRenderer.invoke("connector:open-remote"),
  openSystemBrowser: (url) =>
    ipcRenderer.invoke("connector:open-system-browser", url),
  copyText: (text) => ipcRenderer.invoke("connector:copy", text),
  importProfile: () => ipcRenderer.invoke("connector:import"),
  exportProfile: (profile) => ipcRenderer.invoke("connector:export", profile),
  openLogs: () => ipcRenderer.invoke("connector:open-logs"),
  appInfo: () => ipcRenderer.invoke("connector:app-info"),
  onState: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("connector:state", listener);
    return () => ipcRenderer.removeListener("connector:state", listener);
  },
  onLog: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("connector:log", listener);
    return () => ipcRenderer.removeListener("connector:log", listener);
  },
  onReload: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("connector:reload", listener);
    return () => ipcRenderer.removeListener("connector:reload", listener);
  },
});
