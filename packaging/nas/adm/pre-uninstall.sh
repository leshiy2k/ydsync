#!/bin/sh
# Останавливаем демон перед удалением или обновлением. Данные в /volume1/ydsync остаются.
/usr/local/AppCentral/ydsync/CONTROL/start-stop.sh stop
exit 0
