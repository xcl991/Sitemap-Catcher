Unicode true
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor /SOLID lzma

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"

!define APP "Sitemap Bot"
!define ARP "Software\Microsoft\Windows\CurrentVersion\Uninstall\SitemapBot.Desktop"
!define LOCATION "$LOCALAPPDATA\Programs\Sitemap Bot"
Name "${APP}"
OutFile "${SETUP_FILE}"
InstallDir "${LOCATION}"
BrandingText "${APP} ${APP_VERSION}"
VIProductVersion "${APP_VERSION}.0"
VIAddVersionKey "ProductName" "${APP}"
VIAddVersionKey "ProductVersion" "${APP_VERSION}"
VIAddVersionKey "FileDescription" "Installer Sitemap Bot untuk Windows x64"
VIAddVersionKey "FileVersion" "${APP_VERSION}"
VIAddVersionKey "LegalCopyright" ""

!define MUI_ICON "${APP_ICON}"
!define MUI_UNICON "${APP_ICON}"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\Sitemap Bot.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Buka Sitemap Bot"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Indonesian"

Var stage

!macro Init
    SetShellVarContext current
    SetRegView 64
    StrCpy $INSTDIR "${LOCATION}"
    ${IfNot} ${RunningX64}
        MessageBox MB_OK|MB_ICONSTOP "Sitemap Bot memerlukan Windows 64-bit." /SD IDOK
        SetErrorLevel 1
        Abort
    ${EndIf}
    System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Local\SitemapBotDesktopInstall") p.r0 ?e'
    Pop $1
    ${If} $0 == 0
    ${OrIf} $1 == 183
        MessageBox MB_OK|MB_ICONSTOP "Tutup installer Sitemap Bot yang sedang berjalan." /SD IDOK
        SetErrorLevel 1
        Abort
    ${EndIf}
!macroend

Function .onInit
    !insertmacro Init
FunctionEnd

Function un.onInit
    !insertmacro Init
    ReadRegStr $0 HKCU "${ARP}" "InstallLocation"
    ${If} $0 != $INSTDIR
        MessageBox MB_OK|MB_ICONSTOP "Lokasi instalasi pengguna ini tidak dapat diverifikasi." /SD IDOK
        SetErrorLevel 1
        Abort
    ${EndIf}
FunctionEnd

!macro Backup filename fail
    ${If} ${FileExists} "$INSTDIR\${filename}"
        ClearErrors
        Rename "$INSTDIR\${filename}" "$stage\old\${filename}"
        IfErrors ${fail}
    ${EndIf}
!macroend

!macro Publish filename
    ClearErrors
    Rename "$stage\new\${filename}" "$INSTDIR\${filename}"
    IfErrors undo_publish
!macroend

!macro UndoPublish filename
    ${IfNot} ${FileExists} "$stage\new\${filename}"
        Delete "$INSTDIR\${filename}"
    ${EndIf}
!macroend

!macro Restore filename
    ${If} ${FileExists} "$stage\old\${filename}"
        Rename "$stage\old\${filename}" "$INSTDIR\${filename}"
    ${EndIf}
!macroend

!macro StartStage fail
    ClearErrors
    CreateDirectory "$INSTDIR"
    IfErrors ${fail}
    GetTempFileName $stage "$INSTDIR"
    IfErrors ${fail}
    Delete "$stage"
    CreateDirectory "$stage\old"
    IfErrors ${fail}
!macroend

Section "Sitemap Bot"
    ; A fixed per-user location keeps setup and uninstall scoped to this product.
    StrCpy $INSTDIR "${LOCATION}"
    ReadRegStr $0 HKCU "${ARP}" "InstallLocation"
    ${If} $0 != $INSTDIR
        ${If} ${FileExists} "$INSTDIR\Sitemap Bot.exe"
        ${OrIf} ${FileExists} "$INSTDIR\sitemap-bot.exe"
        ${OrIf} ${FileExists} "$INSTDIR\Uninstall.exe"
        ${OrIf} ${FileExists} "$INSTDIR\THIRD-PARTY-NOTICES.txt"
            MessageBox MB_OK|MB_ICONSTOP "Berkas dengan nama yang sama sudah ada di $INSTDIR. Pindahkan berkas tersebut sebelum memasang." /SD IDOK
            SetErrorLevel 1
            Abort
        ${EndIf}
    ${EndIf}
    !insertmacro StartStage install_failed
    SetOutPath "$stage\new"
    IfErrors stage_failed
    File "${PAYLOAD_DIR}/Sitemap Bot.exe"
    IfErrors stage_failed
    File "${PAYLOAD_DIR}/sitemap-bot.exe"
    IfErrors stage_failed
    File "${PAYLOAD_DIR}/THIRD-PARTY-NOTICES.txt"
    IfErrors stage_failed
    WriteUninstaller "$stage\new\Uninstall.exe"
    IfErrors stage_failed
    SetOutPath "$INSTDIR"
    !insertmacro Backup "Sitemap Bot.exe" restore_files
    !insertmacro Backup "sitemap-bot.exe" restore_files
    !insertmacro Backup "THIRD-PARTY-NOTICES.txt" restore_files
    !insertmacro Backup "Uninstall.exe" restore_files
    !insertmacro Publish "Sitemap Bot.exe"
    !insertmacro Publish "sitemap-bot.exe"
    !insertmacro Publish "THIRD-PARTY-NOTICES.txt"
    !insertmacro Publish "Uninstall.exe"
    ClearErrors
    CreateDirectory "$SMPROGRAMS\Sitemap Bot"
    IfErrors undo_publish
    CreateShortcut "$SMPROGRAMS\Sitemap Bot\Sitemap Bot.lnk" "$INSTDIR\Sitemap Bot.exe"
    IfErrors undo_publish
    WriteRegStr HKCU "${ARP}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${ARP}" "DisplayName" "${APP}"
    WriteRegStr HKCU "${ARP}" "DisplayVersion" "${APP_VERSION}"
    WriteRegStr HKCU "${ARP}" "DisplayIcon" '$\"$INSTDIR\Sitemap Bot.exe$\",0'
    WriteRegStr HKCU "${ARP}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
    WriteRegStr HKCU "${ARP}" "QuietUninstallString" '$\"$INSTDIR\Uninstall.exe$\" /S'
    WriteRegDWORD HKCU "${ARP}" "NoModify" 1
    WriteRegDWORD HKCU "${ARP}" "NoRepair" 1
    IfErrors registration_failed
    RMDir /r "$stage"
    Goto installed

registration_failed:
    ; Restore the old package's files on registered upgrades. For a first
    ; install, remove the partial registration and shortcut we just created.
    ${IfNot} ${FileExists} "$stage\old\Uninstall.exe"
        DeleteRegKey HKCU "${ARP}"
        Delete "$SMPROGRAMS\Sitemap Bot\Sitemap Bot.lnk"
        RMDir "$SMPROGRAMS\Sitemap Bot"
    ${EndIf}
undo_publish:
    !insertmacro UndoPublish "Sitemap Bot.exe"
    !insertmacro UndoPublish "sitemap-bot.exe"
    !insertmacro UndoPublish "THIRD-PARTY-NOTICES.txt"
    !insertmacro UndoPublish "Uninstall.exe"
restore_files:
    !insertmacro Restore "Sitemap Bot.exe"
    !insertmacro Restore "sitemap-bot.exe"
    !insertmacro Restore "THIRD-PARTY-NOTICES.txt"
    !insertmacro Restore "Uninstall.exe"
stage_failed:
    SetOutPath "$TEMP"
    ; Preserve any old file Windows could not move back.
    RMDir /r "$stage\new"
    RMDir "$stage\old"
    RMDir "$stage"
install_failed:
    MessageBox MB_OK|MB_ICONSTOP "Pemasangan gagal. Tutup Sitemap Bot dan CLI, periksa ruang disk serta izin folder, lalu coba lagi." /SD IDOK
    SetErrorLevel 1
    Abort
installed:
SectionEnd

Section "Uninstall"
    StrCpy $INSTDIR "${LOCATION}"
    !insertmacro StartStage uninstall_failed
    !insertmacro Backup "Sitemap Bot.exe" undo_uninstall
    !insertmacro Backup "sitemap-bot.exe" undo_uninstall
    !insertmacro Backup "THIRD-PARTY-NOTICES.txt" undo_uninstall
    !insertmacro Backup "Uninstall.exe" undo_uninstall
    SetOutPath "$TEMP"
    DeleteRegKey HKCU "${ARP}"
    Delete "$SMPROGRAMS\Sitemap Bot\Sitemap Bot.lnk"
    RMDir "$SMPROGRAMS\Sitemap Bot"
    RMDir /r "$stage"
    ; Leave exported reports and any other user-owned files in place.
    RMDir "$INSTDIR"
    Goto uninstalled
undo_uninstall:
    !insertmacro Restore "Sitemap Bot.exe"
    !insertmacro Restore "sitemap-bot.exe"
    !insertmacro Restore "THIRD-PARTY-NOTICES.txt"
    !insertmacro Restore "Uninstall.exe"
    RMDir "$stage\old"
    RMDir "$stage"
uninstall_failed:
    MessageBox MB_OK|MB_ICONSTOP "Penghapusan gagal. Tutup Sitemap Bot dan CLI lalu coba lagi." /SD IDOK
    SetErrorLevel 1
    Abort
uninstalled:
SectionEnd
