"""
Script de Diagnóstico e Validação do Sistema.

Verifica:
- Dependências reais (incluindo aiohttp, python-dotenv e MetaTrader5 no Windows)
- Configurações e variáveis de ambiente (.env)
- Conexão com MT5 e permissão de Algo Trading (AutoTrading)
- Disponibilidade de símbolos e estrutura de diretórios

Uso:
    python diagnostic.py
"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).parent))

from core import MT5Client, configure_logging_from_config, get_logger, load_settings

logger = get_logger(__name__)


class SystemDiagnostic:
    """
    Diagnóstico completo do sistema de trading.
    """

    def __init__(self, config_path: str = "config/settings.json"):
        self.config_path = config_path
        self.config: Dict[str, Any] = {}
        self.issues: List[str] = []
        self.warnings: List[str] = []

    def check_dependencies(self) -> bool:
        print("\n" + "=" * 60)
        print("VERIFICANDO DEPENDÊNCIAS")
        print("=" * 60)

        dependencies = {
            "pandas": "pandas",
            "numpy": "numpy",
            "sklearn": "scikit-learn",
            "joblib": "joblib",
            "aiohttp": "aiohttp",
            "dotenv": "python-dotenv",
        }
        if sys.platform == "win32":
            dependencies["MetaTrader5"] = "MetaTrader5"

        all_ok = True
        for module, package in dependencies.items():
            try:
                __import__(module)
                print(f"✓ {package}")
            except ImportError:
                print(f"✗ {package} - NÃO INSTALADO")
                self.issues.append(f"Dependência faltando: {package}")
                all_ok = False

        if sys.platform != "win32":
            print("ℹ MetaTrader5 ignorado (ambiente não-Windows detectado)")

        return all_ok

    def check_configuration(self) -> bool:
        print("\n" + "=" * 60)
        print("VERIFICANDO CONFIGURAÇÃO (.json + .env)")
        print("=" * 60)

        try:
            self.config = load_settings(self.config_path)
            print("✓ Configuração carregada com sucesso")
        except FileNotFoundError:
            print(f"✗ Arquivo {self.config_path} não encontrado")
            self.issues.append("Arquivo de configuração não encontrado")
            return False
        except json.JSONDecodeError as e:
            print(f"✗ Erro ao parsear JSON: {e}")
            self.issues.append("JSON inválido")
            return False
        except Exception as e:
            print(f"✗ Erro na configuração: {e}")
            self.issues.append(str(e))
            return False

        required_sections = [
            "mt5",
            "trading",
            "risk",
            "strategy",
            "ml",
            "logging",
            "system",
        ]
        for section in required_sections:
            if section in self.config:
                print(f"✓ Seção '{section}' presente")
            else:
                print(f"✗ Seção '{section}' ausente")
                self.issues.append(f"Seção '{section}' ausente na configuração")

        mt5_config = self.config.get("mt5", {})
        if not mt5_config.get("login") or mt5_config.get("login") in (0, 123456789) or not mt5_config.get("password"):
            print("⚠ Credenciais MT5 não configuradas — copie .env.example para .env")
            self.warnings.append("Credenciais MT5 pendentes no arquivo .env")

        risk_config = self.config.get("risk", {})
        if risk_config.get("max_risk_per_trade", 0) > 0.05:
            print("⚠ Risco por trade > 5% — considere reduzir")
            self.warnings.append("Risco por trade elevado (>5%)")

        if risk_config.get("kelly_fraction", 0) > 0.5:
            print("⚠ Kelly fraction > 50% — muito agressivo")
            self.warnings.append("Kelly fraction elevado (>50%)")

        return len(self.issues) == 0

    async def check_mt5_connection(self) -> bool:
        print("\n" + "=" * 60)
        print("TESTANDO CONEXÃO MT5")
        print("=" * 60)

        if sys.platform != "win32":
            print("ℹ Teste de conexão ao terminal MT5 pulado fora do Windows.")
            return True

        mt5_config = self.config.get("mt5", {})
        try:
            client = MT5Client(
                login=mt5_config["login"],
                password=mt5_config["password"],
                server=mt5_config["server"],
                timeout=mt5_config.get("timeout", 60000),
                path=mt5_config.get("path", ""),
            )

            connected = await client.connect()
            if not connected:
                print("✗ Falha ao conectar")
                self.issues.append("Não foi possível conectar ao MT5")
                return False

            print("✓ Conexão estabelecida com sucesso")
            account_info = await client.get_account_info()
            if account_info:
                print("\nInformações da Conta:")
                print(f"  Login: {account_info['login']}")
                print(f"  Servidor: {account_info['server']}")
                print(f"  Saldo: {account_info['balance']:.2f} {account_info['currency']}")
                print(f"  Margem Livre: {account_info['margin_free']:.2f} {account_info['currency']}")
                print(f"  Alavancagem: 1:{account_info['leverage']}")
                if not account_info.get("trade_allowed", True):
                    print("  ✗ Algo Trading DESATIVADO no terminal ou conta!")
                    self.warnings.append(
                        "Ative o botão 'Algo Trading' no MetaTrader 5 para permitir ordens."
                    )

            await client.disconnect()
            return True

        except Exception as e:
            print(f"✗ Erro: {e}")
            self.issues.append(f"Erro ao conectar MT5: {e}")
            return False

    async def check_symbols(self) -> bool:
        if sys.platform != "win32":
            return True

        print("\n" + "=" * 60)
        print("VERIFICANDO SÍMBOLOS")
        print("=" * 60)

        mt5_config = self.config.get("mt5", {})
        symbols = self.config.get("trading", {}).get("symbols", [])
        if not symbols:
            self.warnings.append("Nenhum símbolo configurado")
            return False

        try:
            client = MT5Client(
                login=mt5_config["login"],
                password=mt5_config["password"],
                server=mt5_config["server"],
                timeout=mt5_config.get("timeout", 60000),
                path=mt5_config.get("path", ""),
            )
            await client.connect()

            all_ok = True
            for symbol in symbols:
                symbol_info = await client.get_symbol_info(symbol)
                if symbol_info:
                    print(
                        f"✓ {symbol} | Spread: {symbol_info['spread']} pts | "
                        f"Lote: {symbol_info['volume_min']}..{symbol_info['volume_max']}"
                    )
                else:
                    print(f"✗ {symbol} - não disponível")
                    self.issues.append(f"Símbolo {symbol} não disponível")
                    all_ok = False

            await client.disconnect()
            return all_ok
        except Exception as e:
            print(f"✗ Erro ao verificar símbolos: {e}")
            self.issues.append(f"Erro ao verificar símbolos: {e}")
            return False

    def check_directories(self) -> bool:
        print("\n" + "=" * 60)
        print("VERIFICANDO ESTRUTURA DE DIRETÓRIOS")
        print("=" * 60)

        required_dirs = [
            "config",
            "core",
            "data",
            "strategies",
            "execution",
            "risk",
            "models",
        ]
        all_ok = True
        for dir_name in required_dirs:
            dir_path = Path(dir_name)
            if dir_path.exists():
                print(f"✓ {dir_name}/")
            else:
                print(f"✗ {dir_name}/ - não encontrado")
                self.issues.append(f"Diretório {dir_name}/ não encontrado")
                all_ok = False
        return all_ok

    def print_summary(self) -> None:
        print("\n" + "=" * 60)
        print("SUMÁRIO DO DIAGNÓSTICO")
        print("=" * 60)

        if not self.issues and not self.warnings:
            print("\n✓✓✓ SISTEMA PRONTO PARA OPERAR ✓✓✓")
        else:
            if self.issues:
                print(f"\n✗ PROBLEMAS ENCONTRADOS ({len(self.issues)}):")
                for i, issue in enumerate(self.issues, 1):
                    print(f"  {i}. {issue}")
            if self.warnings:
                print(f"\n⚠ AVISOS ({len(self.warnings)}):")
                for i, warning in enumerate(self.warnings, 1):
                    print(f"  {i}. {warning}")
        print("\n" + "=" * 60)

    async def run_full_diagnostic(self) -> bool:
        deps_ok = self.check_dependencies()
        config_ok = self.check_configuration()
        dirs_ok = self.check_directories()

        mt5_ok = False
        symbols_ok = False
        if config_ok:
            mt5_ok = await self.check_mt5_connection()
            if mt5_ok:
                symbols_ok = await self.check_symbols()

        self.print_summary()
        return deps_ok and config_ok and dirs_ok and mt5_ok and symbols_ok


async def main() -> None:
    try:
        configure_logging_from_config("config/settings.json")
    except Exception:
        pass

    diagnostic = SystemDiagnostic()
    success = await diagnostic.run_full_diagnostic()
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nDiagnóstico interrompido")
    except Exception as e:
        print(f"\nErro no diagnóstico: {e}")
        sys.exit(1)
