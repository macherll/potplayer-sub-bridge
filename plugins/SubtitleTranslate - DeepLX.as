/*
	Real time subtitle translate for PotPlayer using DeepLX / deeplx-local / Local Bridge
*/

// void OnInitialize()
// void OnFinalize()
// string GetTitle()
// string GetVersion()
// string GetDesc()
// string GetLoginTitle()
// string GetLoginDesc()
// string GetUserText()
// string GetPasswordText()
// string ServerLogin(string User, string Pass)
// void ServerLogout()
// array<string> GetSrcLangs()
// array<string> GetDstLangs()
// string Translate(string Text, string &in SrcLang, string &in DstLang)

string BRIDGE_URL = "http://127.0.0.1:18960";
string DEFAULT_DEEPLX_URL = "http://127.0.0.1:62155/translate";
string UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

string custom_url = "";
string custom_token = "";

array<string> SrcLangTable =
{
	"en",
	"ja",
	"ko",
	"zh",
	"fr",
	"de",
	"es",
	"ru",
	"it",
	"pt",
	"nl",
	"pl",
	"tr",
	"uk",
	"ar",
	"id",
	"vi",
	"th"
};

array<string> DstLangTable =
{
	"zh-CN",
	"zh-TW",
	"en-US",
	"en-GB",
	"ja",
	"ko",
	"fr",
	"de",
	"es",
	"ru",
	"it",
	"pt-PT",
	"pt-BR",
	"nl",
	"pl",
	"tr",
	"uk",
	"ar",
	"id",
	"vi",
	"th"
};

string GetTitle()
{
	return "{$CP936=DeepLX 实时翻译 (本地助手)$}{$CP950=DeepLX 即時翻譯 (本地助手)$}{$CP0=DeepLX Translate (Bridge)$}";
}

string GetVersion()
{
	return "1.0";
}

string GetDesc()
{
	return "DeepLX / deeplx-local / Local Bridge Real-Time Translator";
}

string GetLoginTitle()
{
	return "配置 DeepLX 接口（首次使用填写）";
}

string GetLoginDesc()
{
	return "填入 DeepLX 地址（如 http://127.0.0.1:62155/translate），留空或填 bridge 则使用本地字幕助手配置";
}

string GetUserText()
{
	return "DeepLX URL:";
}

string GetPasswordText()
{
	return "Token (可选):";
}

string JsonEscape(string s)
{
	s.replace("\\", "\\\\");
	s.replace("\"", "\\\"");
	s.replace("\r", "\\r");
	s.replace("\n", "\\n");
	s.replace("\t", "\\t");
	return s;
}

string NormalizeDeepLLang(string lang, bool isTarget)
{
	string l = lang;
	l.Trim();
	l.MakeLower();
	if (l.empty() || l == "auto") return isTarget ? "ZH" : "auto";
	if (l == "zh-cn" || l == "zh-hans" || l == "zh") return "ZH";
	if (l == "zh-tw" || l == "zh-hant" || l == "zh-hk") return isTarget ? "ZH-HANT" : "ZH";
	if (l == "en-us") return isTarget ? "EN-US" : "EN";
	if (l == "en-gb") return isTarget ? "EN-GB" : "EN";
	l.MakeUpper();
	return l;
}

string HttpPostJson(string url, string jsonBody, string extraHeader = "")
{
	string header = "Content-Type: application/json\r\nAccept: application/json\r\n" + extraHeader;
	uintptr http = HostOpenHTTP(url, UserAgent, header, jsonBody);
	string resp = "";
	if (http != 0)
	{
		resp = HostGetContentHTTP(http);
		HostCloseHTTP(http);
	}
	return resp;
}

string ParseTranslatedJson(string json)
{
	if (json.empty()) return "";
	JsonReader Reader;
	JsonValue Root;
	if (Reader.parse(json, Root) && Root.isObject())
	{
		JsonValue data = Root["data"];
		if (data.isString() && !data.asString().empty())
		{
			return data.asString();
		}
		JsonValue text = Root["text"];
		if (text.isString() && !text.asString().empty())
		{
			return text.asString();
		}
		JsonValue translations = Root["translations"];
		if (translations.isArray() && translations.size() > 0)
		{
			string ret = "";
			for (int i = 0, len = translations.size(); i < len; i++)
			{
				JsonValue item = translations[i];
				if (item.isObject() && item["text"].isString())
				{
					if (!ret.empty()) ret += "\n";
					ret += item["text"].asString();
				}
			}
			return ret;
		}
	}
	return "";
}

string ServerLogin(string User, string Pass)
{
	User.Trim();
	Pass.Trim();
	if (User == "bridge" || User == "local")
	{
		custom_url = "";
	}
	else
	{
		custom_url = User;
	}
	custom_token = Pass;

	// Sync entered DeepLX config to local bridge if running
	if (!custom_url.empty())
	{
		string post = "{\"url\":\"" + JsonEscape(custom_url) + "\",\"token\":\"" + JsonEscape(custom_token) + "\"}";
		HttpPostJson(BRIDGE_URL + "/api/config/deeplx", post);
	}
	return "200 ok";
}

void ServerLogout()
{
	custom_url = "";
	custom_token = "";
}

array<string> GetSrcLangs()
{
	array<string> ret = SrcLangTable;
	ret.insertAt(0, "");
	return ret;
}

array<string> GetDstLangs()
{
	array<string> ret = DstLangTable;
	return ret;
}

string Translate(string Text, string &in SrcLang, string &in DstLang)
{
	string input = Text;
	input.Trim();
	if (input.empty()) return "";

	string src = NormalizeDeepLLang(SrcLang, false);
	string dst = NormalizeDeepLLang(DstLang, true);

	// 1. Prefer local bridge (supports SQLite cache + multi-node racing + GUI config)
	string bridgePost = "{\"text\":\"" + JsonEscape(input) + "\",\"source_lang\":\"" + JsonEscape(src) + "\",\"target_lang\":\"" + JsonEscape(dst) + "\"";
	if (!custom_url.empty())
	{
		bridgePost += ",\"deeplx_url\":\"" + JsonEscape(custom_url) + "\"";
	}
	if (!custom_token.empty())
	{
		bridgePost += ",\"deeplx_token\":\"" + JsonEscape(custom_token) + "\"";
	}
	bridgePost += "}";

	string resp = HttpPostJson(BRIDGE_URL + "/api/translate", bridgePost);
	string translated = ParseTranslatedJson(resp);

	// 2. Fallback: call DeepLX / deeplx-local directly if local bridge is not running
	if (translated.empty())
	{
		string directUrl = custom_url.empty() ? DEFAULT_DEEPLX_URL : custom_url;
		string directPost = "{\"text\":\"" + JsonEscape(input) + "\",\"source_lang\":\"" + JsonEscape(src) + "\",\"target_lang\":\"" + JsonEscape(dst) + "\"}";
		string authHeader = custom_token.empty() ? "" : ("Authorization: Bearer " + custom_token + "\r\n");
		string directResp = HttpPostJson(directUrl, directPost, authHeader);
		translated = ParseTranslatedJson(directResp);
	}

	if (!translated.empty())
	{
		translated.Trim();
		SrcLang = "UTF8";
		DstLang = "UTF8";
		return translated;
	}
	return "";
}
