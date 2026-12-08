Unicode true
ManifestDPIAware true
RequestExecutionLevel user
SetCompressor /SOLID lzma

!include "MUI2.nsh"

!ifndef APP_VERSION
  !define APP_VERSION "0.1.0"
!endif
!ifndef APP_VERSION_QUAD
  !define APP_VERSION_QUAD "0.1.0.0"
!endif
!ifndef PAYLOAD_DIR
  !error "PAYLOAD_DIR is required"
!endif
!ifndef OUTPUT_FILE
  !error "OUTPUT_FILE is required"
!endif
!ifndef ICON_FILE
  !error "ICON_FILE is required"
!endif

Name "Prisma 连接器"
OutFile "${OUTPUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\PrismaConnector"
InstallDirRegKey HKCU "Software\Prisma\Connector" "InstallDir"
BrandingText "Prisma 连接器 ${APP_VERSION}"

!define MUI_ABORTWARNING
!define MUI_ICON "${ICON_FILE}"
!define MUI_UNICON "${ICON_FILE}"
!define MUI_FINISHPAGE_RUN "$INSTDIR\PrismaConnector.exe"
!define MUI_FINISHPAGE_RUN_TEXT "启动 Prisma 连接器"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"

VIProductVersion "${APP_VERSION_QUAD}"
VIAddVersionKey "ProductName" "Prisma 连接器"
VIAddVersionKey "CompanyName" "Prisma"
VIAddVersionKey "FileDescription" "Prisma 多用户服务 SSH 连接器"
VIAddVersionKey "FileVersion" "${APP_VERSION}"
VIAddVersionKey "ProductVersion" "${APP_VERSION}"
VIAddVersionKey "LegalCopyright" "Internal distribution"

Section "Prisma 连接器" SEC_INSTALL
  SetShellVarContext current
  SetOutPath "$INSTDIR"
  File /r "${PAYLOAD_DIR}\*.*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  WriteRegStr HKCU "Software\Prisma\Connector" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\Prisma\Connector" "Version" "${APP_VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector" "DisplayName" "Prisma 连接器"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector" "DisplayIcon" "$INSTDIR\PrismaConnector.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector" "Publisher" "Prisma"
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector" "NoRepair" 1

  CreateDirectory "$SMPROGRAMS\Prisma"
  CreateShortcut "$SMPROGRAMS\Prisma\Prisma 连接器.lnk" "$INSTDIR\PrismaConnector.exe"
  CreateShortcut "$DESKTOP\Prisma 连接器.lnk" "$INSTDIR\PrismaConnector.exe"
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  Delete "$SMPROGRAMS\Prisma\Prisma 连接器.lnk"
  RMDir "$SMPROGRAMS\Prisma"
  Delete "$DESKTOP\Prisma 连接器.lnk"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismaConnector"
  DeleteRegKey HKCU "Software\Prisma\Connector"
  RMDir /r "$INSTDIR"
SectionEnd
