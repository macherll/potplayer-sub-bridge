/*
	Multi-source online subtitle search for PotPlayer via Local Bridge
	Supports: Xunlei, SubtitleCat, Assrt, SubDL, OpenSubtitles (editable keyword in PotPlayer Alt+D)
*/

// void OnInitialize()
// void OnFinalize()
// string GetTitle()
// string GetVersion()
// string GetDesc()
// string ServerCheck(string User, string Pass)
// string GetLanguages()
// string SubtitleWebSearch(string MovieFileName, dictionary MovieMetaData)
// array<dictionary> SubtitleSearch(string MovieFileName, dictionary MovieMetaData)
// string SubtitleDownload(string id)

string BRIDGE_URL = "http://127.0.0.1:18960";
string UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

string GetTitle()
{
	return "MultiSource 多源聚合 (迅雷/SubtitleCat/伪射手/SubDL)";
}

string GetVersion()
{
	return "1.0";
}

string GetDesc()
{
	return "http://127.0.0.1:18960";
}

string GetLanguages()
{
	return "zh,en,ja,ko";
}

string ServerCheck(string User, string Pass)
{
	string resp = HostUrlGetString(BRIDGE_URL + "/health", UserAgent);
	if (resp.empty()) return "请先启动 PotPlayer 字幕助手 (127.0.0.1:18960)";
	return "200 OK";
}

string ExtractQuery(string MovieFileName, dictionary MovieMetaData)
{
	string title = "";
	if (MovieMetaData.exists("title"))
	{
		title = string(MovieMetaData["title"]);
		title.Trim();
	}
	if (title.empty())
	{
		title = MovieFileName;
		title.Trim();
	}
	return title;
}

string SubtitleWebSearch(string MovieFileName, dictionary MovieMetaData)
{
	string q = ExtractQuery(MovieFileName, MovieMetaData);
	return "https://www.subtitlecat.com/index.php?search=" + HostUrlEncode(q);
}

array<dictionary> SubtitleSearch(string MovieFileName, dictionary MovieMetaData)
{
	array<dictionary> ret;
	string q = "";
	if (MovieMetaData.exists("title"))
	{
		q = string(MovieMetaData["title"]);
		q.Trim();
	}
	string metaFileName = "";
	if (MovieMetaData.exists("fileName"))
	{
		metaFileName = string(MovieMetaData["fileName"]);
		metaFileName.Trim();
	}

	string url = BRIDGE_URL + "/api/subtitles/search?direct_only=1"
		+ "&q=" + HostUrlEncode(q)
		+ "&filename=" + HostUrlEncode(MovieFileName)
		+ "&meta_filename=" + HostUrlEncode(metaFileName);

	string json = HostUrlGetString(url, UserAgent);
	if (json.empty()) return ret;

	JsonReader Reader;
	JsonValue Root;
	if (Reader.parse(json, Root) && Root.isObject())
	{
		JsonValue items = Root["items"];
		if (items.isArray())
		{
			for (int i = 0, len = items.size(); i < len; i++)
			{
				JsonValue sub = items[i];
				if (sub.isObject() && sub["id"].isString())
				{
					dictionary item;
					item["id"] = sub["id"].asString();

					if (sub["title"].isString())
						item["fileName"] = sub["title"].asString();
					else if (sub["fileName"].isString())
						item["fileName"] = sub["fileName"].asString();

					if (sub["language"].isString())
						item["language"] = sub["language"].asString();
					else
						item["language"] = "zh";

					if (sub["lang"].isString())
						item["lang"] = sub["lang"].asString();

					if (sub["format"].isString())
						item["format"] = sub["format"].asString();
					else
						item["format"] = "srt";

					ret.insertLast(item);
				}
			}
		}
	}
	return ret;
}

string SubtitleDownload(string id)
{
	if (id.empty()) return "";
	string url = BRIDGE_URL + "/api/subtitles/download?id=" + HostUrlEncode(id);
	return HostUrlGetString(url, UserAgent);
}
