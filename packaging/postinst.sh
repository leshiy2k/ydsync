# старая системная служба (версии до 0.14, работала от отдельного пользователя) больше не нужна
systemctl disable --now ydsync.service >/dev/null 2>&1 || true
# служба пользователя: включается для всех, стартует при входе каждого пользователя в систему
systemctl --global enable ydsync.service >/dev/null 2>&1 || true
echo "ydsync установлен. Он работает от имени того, кто вошёл в систему, и хранит всё в его домашнем каталоге:"
echo "  зеркало ~/YandexDisk, настройки ~/.config/ydsync/config.toml, база ~/.local/share/ydsync"
echo "Запуск без перезахода (обычным пользователем, не через sudo): systemctl --user enable --now ydsync"
echo "Дальше: значок в трее или http://localhost:8384/ → вкладка «Аккаунт» → «Войти»."
exit 0
